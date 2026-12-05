"""
Сквозной тест бота целиком — без настоящего Telegram.

Идея: подменяем «сеть» бота (session) на заглушку FakeSession. Бот думает,
что отправляет запросы в Telegram, а на самом деле заглушка записывает их
в список и возвращает правдоподобные ответы. Обновления (сообщения
и нажатия кнопок) мы скармливаем диспетчеру сами через dp.feed_update.

Так проверяется весь путь: middleware → фильтры → обработчики → services → база,
и ловятся ошибки, которые юнит-тесты services не видят (опечатка в имени
кнопки, неверный параметр обработчика и т.п.).

Сценарий: шеф создаёт блюда и выпуск → подключает группу → публикует →
клиент заказывает → шеф видит заказ → клиент отменяет → шеф закрывает приём.
"""

import itertools
from datetime import datetime, timezone

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import (
    EditMessageText,
    GetChatMember,
    GetMe,
    SendDocument,
    SendMediaGroup,
    TelegramMethod,
)
from aiogram.types import CallbackQuery, Chat, ChatMemberAdministrator, Location, Message, PhotoSize, Update, User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from culinary_bot.bot import jobs
from culinary_bot.bot.callbacks import AdmCb, CardCb, CheckoutCb, DishCb, FieldCb, IssueCb, ListCb, MyOrderCb
from culinary_bot.bot.handlers import build_router
from culinary_bot.bot.middlewares import ActorMiddleware, DbSessionMiddleware
from culinary_bot.db.models import Dish, Issue, IssueStatus, Order, OrderStatus
from culinary_bot.services import admins as admin_service

OWNER = 1
CLIENT = 2
GROUP = -100500
BOT_ID = 999

_ids = itertools.count(1000)


class FakeSession(BaseSession):
    """Заглушка «сети»: записывает все вызовы Telegram API и отвечает правдоподобно."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod] = []
        # id сообщений-фото: у них нет текста, и Telegram не даёт делать им edit_text.
        self.photo_message_ids: set[int] = set()
        self.block_user_links = False

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        # Как настоящий Telegram: больше 100 кнопок под сообщением — ошибка
        # («reply markup is too long»). Ловит списки без страниц.
        markup = getattr(method, "reply_markup", None)
        if markup is not None and hasattr(markup, "inline_keyboard"):
            buttons = sum(len(row) for row in markup.inline_keyboard)
            if buttons > 100:
                raise TelegramBadRequest(method=method, message=f"Bad Request: reply markup is too long ({buttons})")
        # Скрытый аккаунт: Telegram не пускает кнопку-ссылку tg://user?id=…
        # (BUTTON_USER_PRIVACY_RESTRICTED). Включается в тесте флагом.
        if self.block_user_links and markup is not None and hasattr(markup, "inline_keyboard"):
            if any((b.url or "").startswith("tg://user") for row in markup.inline_keyboard for b in row):
                raise TelegramBadRequest(method=method, message="Bad Request: BUTTON_USER_PRIVACY_RESTRICTED")
        # Ведём себя как настоящий Telegram: edit_text у фото — ошибка.
        if isinstance(method, EditMessageText) and method.message_id in self.photo_message_ids:
            raise TelegramBadRequest(method=method, message="Bad Request: there is no text in the message to edit")
        if isinstance(method, GetMe):
            return User(id=BOT_ID, is_bot=True, first_name="Bot", username="test_bot")
        if isinstance(method, GetChatMember):
            # model_construct — создать объект без проверки всех обязательных полей
            # (их у админа группы десятки, а нам важны два).
            return ChatMemberAdministrator.model_construct(
                status="administrator", user=User(id=BOT_ID, is_bot=True, first_name="Bot"), can_delete_messages=True
            )
        if isinstance(method, SendMediaGroup):
            return [fake_message(method.chat_id) for _ in method.media]
        chat_id = getattr(method, "chat_id", None)
        if chat_id is not None and type(method).__name__.startswith(("Send", "Edit")):
            return fake_message(chat_id)
        if isinstance(method, SendDocument):
            return fake_message(method.chat_id)
        return True

    async def close(self):  # pragma: no cover - нечего закрывать
        pass

    async def stream_content(self, *args, **kwargs):  # pragma: no cover
        yield b""

    def texts(self) -> list[str]:
        """Все тексты, которые бот отправил или подставил при редактировании."""
        out = []
        for call in self.calls:
            for attr in ("text", "caption"):
                value = getattr(call, attr, None)
                if isinstance(value, str):
                    out.append(value)
        return out


def fake_message(
    chat_id, text: str = "", user_id: int | None = None, photo: bool = False, reply_to: Message | None = None
) -> Message:
    chat_type = "supergroup" if chat_id and int(chat_id) < 0 else "private"
    return Message(
        reply_to_message=reply_to,
        message_id=next(_ids),
        date=datetime.now(timezone.utc),
        chat=Chat(id=int(chat_id), type=chat_type),
        from_user=User(id=user_id or BOT_ID, is_bot=user_id is None, first_name="X", username=f"u{user_id}"),
        text=None if photo else (text or None),
        photo=[PhotoSize(file_id="ph", file_unique_id="u", width=10, height=10)] if photo else None,
        caption=text if photo else None,
    )


class Harness:
    """Удобные методы «пользователь пишет», «нажимает кнопку», «прошло 10 минут»."""

    def __init__(self, dp: Dispatcher, bot: Bot, fake: FakeSession) -> None:
        self.dp, self.bot, self.fake = dp, bot, fake

    async def send(self, user_id: int, text: str, chat_id: int | None = None, reply_to_id: int | None = None) -> Message:
        """Сообщение от пользователя. reply_to_id — ответ на сообщение с этим id (например, на пост лавки)."""
        reply_to = None
        if reply_to_id is not None:
            reply_to = Message(
                message_id=reply_to_id, date=datetime.now(timezone.utc), chat=Chat(id=int(chat_id or user_id), type="supergroup")
            )
        msg = fake_message(chat_id or user_id, text, user_id, reply_to=reply_to)
        await self.dp.feed_update(self.bot, Update(update_id=next(_ids), message=msg))
        return msg

    async def send_photo(self, user_id: int, caption: str = "", chat_id: int | None = None) -> None:
        """Прислать фото (например, скрин для инструкции)."""
        msg = fake_message(chat_id or user_id, caption, user_id, photo=True)
        await self.dp.feed_update(self.bot, Update(update_id=next(_ids), message=msg))

    async def time_passes(self) -> None:
        """Прошло 10 минут: фоновая задача шлёт шефу сводки изменений (minutes=0 — сразу)."""
        await jobs.send_due_changes(self.bot, self.maker, minutes=0)

    async def location(self, user_id: int, lat: float, lon: float) -> None:
        """Клиент отправил точку на карте."""
        msg = fake_message(user_id, user_id=user_id).model_copy(update={"text": None, "location": Location(latitude=lat, longitude=lon)})
        await self.dp.feed_update(self.bot, Update(update_id=next(_ids), message=msg))

    async def click(self, user_id: int, data, photo: bool = False) -> None:
        """Нажатие кнопки. photo=True — кнопка под сообщением-фото (как у карточки блюда)."""
        message = fake_message(user_id, photo=photo)
        if photo:
            self.fake.photo_message_ids.add(message.message_id)
        cb = CallbackQuery(
            id=str(next(_ids)),
            from_user=User(id=user_id, is_bot=False, first_name="X", username=f"u{user_id}"),
            chat_instance="ci",
            message=message,
            data=data.pack(),
        )
        await self.dp.feed_update(self.bot, Update(update_id=next(_ids), callback_query=cb))


@pytest.fixture
async def harness(session, monkeypatch):
    from culinary_bot.bot import publisher

    monkeypatch.setattr(publisher, "AUTO_DELETE", False)
    engine = session.bind
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        await admin_service.ensure_owner(s, OWNER)
        await s.commit()
    fake = FakeSession()
    bot = Bot("42:TEST", session=fake)
    dp = Dispatcher(storage=MemoryStorage(), bot_username="test_bot")
    dp.update.outer_middleware(DbSessionMiddleware(maker))
    dp.update.outer_middleware(ActorMiddleware())
    # Роутеры обработчиков — объекты уровня модуля, и aiogram не даёт
    # подключить один роутер к двум диспетчерам. В боте диспетчер один,
    # а в тестах — новый на каждый тест, поэтому «отцепляем» роутеры вручную.
    from culinary_bot.bot import handlers as handlers_pkg

    for name in dir(handlers_pkg):
        module = getattr(handlers_pkg, name)
        router = getattr(module, "router", None)
        if router is not None:
            router._parent_router = None
    dp.include_router(build_router())
    h = Harness(dp, bot, fake)
    h.maker = maker
    return h


async def test_full_issue_flow(harness):
    h = harness

    # --- Шеф: два блюда в каталоге -------------------------------------
    await h.send(OWNER, "/admin")
    for name, price in [("Гороховый суп", "10"), ("Биточки", "12,5")]:
        await h.click(OWNER, DishCb(action="new"))
        await h.send(OWNER, name)  # название
        await h.click(OWNER, DishCb(action="skip"))  # эмодзи
        await h.send(OWNER, "Очень вкусно")  # описание
        await h.send(OWNER, "горох, рёбрышки, лук")  # состав
        await h.send(OWNER, "700 г")  # порция
        await h.send(OWNER, price)  # цена
        await h.click(OWNER, DishCb(action="skip"))  # фото
    async with h.maker() as s:
        dishes = list(await s.scalars(select(Dish)))
    assert sorted(d.price_cents for d in dishes) == [1000, 1250]

    # --- Шеф: выпуск ----------------------------------------------------
    await h.click(OWNER, IssueCb(action="new"))
    await h.send(OWNER, "GREAT HITS")
    await h.send(OWNER, "Last call, хомячки мои!")  # шапка спрашивается сразу после названия
    async with h.maker() as s:
        issue = await s.scalar(select(Issue))
        assert issue.header == "Last call, хомячки мои!"
    for d in dishes:
        await h.click(OWNER, IssueCb(action="add_dish", issue_id=issue.id, dish_id=d.id))
    await h.click(OWNER, IssueCb(action="preview", issue_id=issue.id))
    assert "Всё верно?" in h.fake.texts()[-1]  # кнопки под предпросмотром

    # Публикация без группы — отказ; подключаем группу и публикуем.
    await h.click(OWNER, IssueCb(action="publish", issue_id=issue.id))
    await h.send(OWNER, "/connect", chat_id=GROUP)
    await h.click(OWNER, IssueCb(action="publish_yes", issue_id=issue.id))
    async with h.maker() as s:
        issue = await s.get(Issue, issue.id)
        assert issue.status == IssueStatus.OPEN
        assert issue.group_text_message_id is not None
        soup, patties = issue.items

    # --- Клиент заказывает ---------------------------------------------
    await h.send(CLIENT, "/start menu")
    await h.click(CLIENT, CardCb(action="comp", index=0, item_id=soup.id))
    assert any("Состав: горох" in t for t in h.fake.texts())
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=soup.id))
    await h.click(CLIENT, CardCb(action="show", index=1))
    await h.click(CLIENT, CheckoutCb(action="list"))
    await h.click(CLIENT, ListCb(action="plus", item_id=patties.id))
    await h.click(CLIENT, ListCb(action="plus", item_id=patties.id))
    await h.click(CLIENT, ListCb(action="next"))
    await h.click(CLIENT, CheckoutCb(action="confirm"))
    await h.click(CLIENT, CheckoutCb(action="privacy"))
    await h.send(CLIENT, "Ева")
    await h.send(CLIENT, "abc")  # неверный телефон — бот переспросит
    await h.send(CLIENT, "+995 555 123 456")
    await h.click(CLIENT, CheckoutCb(action="delivery"))
    await h.location(CLIENT, 42.28, 18.84)  # точка на карте
    await h.send(CLIENT, "подъезд 2, этаж 3")  # уточнение
    await h.send(CLIENT, "позвонить за час")

    async with h.maker() as s:
        order = await s.scalar(select(Order))
        assert order is not None, "заказ не создан"
        assert order.total_cents == 1000 + 2 * 1250
        # «Как найти» — отдельным полем (решение от 29.11); адрес по карте в тестах не ищется.
        assert order.map_url and order.address_note == "подъезд 2, этаж 3"
    assert "№" not in [t for t in h.fake.texts() if "Ваш заказ принят" in t][0]  # клиенту без номера

    # С 29.11 заказ уходит шефу и в группу сразу, без 10-минутного ожидания.
    async with h.maker() as s:
        order = await s.get(Order, order.id)
        assert order.confirmed_at is not None
        assert order.group_message_id is not None  # пост в группе опубликован
    sent = "\n".join(h.fake.texts())
    assert "Поступил заказ" in sent
    assert "Новый заказ" in sent
    assert "+995" not in [t for t in h.fake.texts() if "Поступил заказ" in t][0]  # пост анонимный

    # --- Клиент смотрит заказы и отменяет -------------------------------
    await h.send(CLIENT, "🧾 Мои заказы")
    await h.click(CLIENT, MyOrderCb(action="cancel", order_id=order.id))
    await h.click(CLIENT, MyOrderCb(action="cancel_yes", order_id=order.id))
    async with h.maker() as s:
        order = await s.get(Order, order.id)
        assert order.status == OrderStatus.CANCELLED
    assert any("отменён" in t for t in h.fake.texts())

    # --- Повторный заказ: данные сохранены ------------------------------
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=soup.id))
    await h.click(CLIENT, CheckoutCb(action="list"))
    await h.click(CLIENT, ListCb(action="next"))
    await h.click(CLIENT, CheckoutCb(action="confirm"))
    await h.click(CLIENT, CheckoutCb(action="data_ok"))
    await h.click(CLIENT, CheckoutCb(action="skip"))
    async with h.maker() as s:
        orders = list(await s.scalars(select(Order).order_by(Order.id)))
        assert len(orders) == 2 and orders[1].status == OrderStatus.ACCEPTED

    # «✏️ Изменить»: −/+ прямо в заказе; шефу — сводка через 10 минут после последней правки.
    from culinary_bot.bot.callbacks import OrderEditCb

    await h.click(CLIENT, MyOrderCb(action="edit", order_id=orders[1].id))
    assert "Изменение заказа" in h.fake.texts()[-1]
    await h.click(CLIENT, OrderEditCb(action="plus", order_id=orders[1].id, item_id=soup.id))
    await h.click(CLIENT, OrderEditCb(action="minus", order_id=orders[1].id, item_id=soup.id))
    await h.click(CLIENT, OrderEditCb(action="minus", order_id=orders[1].id, item_id=soup.id))
    assert any("отмените заказ" in t for t in h.fake.texts()[-2:])  # последний суп — только отменой
    await h.click(CLIENT, OrderEditCb(action="plus", order_id=orders[1].id, item_id=soup.id))
    await h.click(CLIENT, OrderEditCb(action="done", order_id=orders[1].id))
    assert not any("Изменение заказа</b> —" in t for t in h.fake.texts())  # шефу ещё ничего
    await h.time_passes()
    change = [t for t in h.fake.texts() if "Изменение заказа</b> —" in t]
    assert change and "1 → 2" in change[-1] and "(было 10 €)" in change[-1]

    # --- Чужой клиент не может отменить чужой заказ --------------------
    await h.click(3, MyOrderCb(action="cancel_yes", order_id=orders[1].id))
    async with h.maker() as s:
        assert (await s.get(Order, orders[1].id)).status == OrderStatus.ACCEPTED

    # --- Не-админ не попадает в админку ---------------------------------
    calls_before = len(h.fake.calls)
    await h.click(CLIENT, AdmCb(section="issues"))
    assert any("устарела" in (getattr(c, "text", "") or "") for c in h.fake.calls[calls_before:])

    # --- Шеф: Excel, закрытие приёма, завершение ------------------------
    await h.click(OWNER, IssueCb(action="excel", issue_id=issue.id))
    # Клиент поправил заказ после Excel и сразу — закрытие приёма: сводка уходит
    # шефу без ожидания 10 минут, с предупреждением про устаревшую таблицу.
    await h.click(CLIENT, OrderEditCb(action="plus", order_id=orders[1].id, item_id=soup.id))
    await h.click(OWNER, IssueCb(action="close", issue_id=issue.id))
    await h.click(OWNER, IssueCb(action="close_yes", issue_id=issue.id))
    async with h.maker() as s:
        assert (await s.get(Issue, issue.id)).status == IssueStatus.CLOSED
        assert (await s.get(Order, orders[1].id)).changes_since is None
    assert any("Приём заказов" in t and "закрыт" in t for t in h.fake.texts())
    assert any("Изменение заказа" in t and "2 → 3" in t and "Таблица изменилась" in t for t in h.fake.texts())
    # После закрытия менять ещё можно — до выдачи (ответ шефа №9).
    await h.click(CLIENT, OrderEditCb(action="minus", order_id=orders[1].id, item_id=soup.id))
    async with h.maker() as s:
        assert (await s.get(Order, orders[1].id)).changes_since is not None

    await h.click(OWNER, IssueCb(action="announce", issue_id=issue.id))
    await h.send(OWNER, "Всё готово, развожу во вторник")
    await h.click(OWNER, IssueCb(action="announce_yes", issue_id=issue.id))
    assert any("развожу во вторник" in t and "К оплате" in t for t in h.fake.texts())

    await h.click(OWNER, IssueCb(action="finish_yes", issue_id=issue.id))
    async with h.maker() as s:
        assert (await s.get(Issue, issue.id)).status == IssueStatus.FINISHED

    # Лавка закрыта — клиент видит понятное сообщение.
    await h.send(CLIENT, "🍽 Меню")
    assert "Шеф ещё не открыл лавку" in h.fake.texts()[-1]


async def test_admin_tools(harness):
    """Правки открытого выпуска, позиции от шефа, лишние порции, приглашение админа."""
    from culinary_bot.bot.callbacks import AdminsCb, AOrderCb, ItemCb
    from culinary_bot.db.models import AdminInvite

    h = harness
    # Быстрая подготовка: блюдо, выпуск, группа, публикация.
    await h.click(OWNER, DishCb(action="new"))
    await h.send(OWNER, "Суп")
    for _ in range(4):  # эмодзи, описание, состав, порция
        await h.click(OWNER, DishCb(action="skip"))
    await h.send(OWNER, "10")
    await h.click(OWNER, DishCb(action="skip"))
    await h.click(OWNER, IssueCb(action="new"))
    await h.send(OWNER, "Выпуск")
    await h.click(OWNER, IssueCb(action="view", issue_id=1))  # «Пропустить» шапку
    async with h.maker() as s:
        issue = await s.scalar(select(Issue))
        dish = await s.scalar(select(Dish))
    await h.click(OWNER, IssueCb(action="add_dish", issue_id=issue.id, dish_id=dish.id))
    await h.send(OWNER, "/connect", chat_id=GROUP)
    await h.click(OWNER, IssueCb(action="publish_yes", issue_id=issue.id))
    async with h.maker() as s:
        item = (await s.get(Issue, issue.id)).items[0]

    # Клиент заказывает 2 супа.
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=item.id))
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=item.id))
    await h.click(CLIENT, CheckoutCb(action="list"))
    await h.click(CLIENT, ListCb(action="next"))
    await h.click(CLIENT, CheckoutCb(action="confirm"))
    await h.click(CLIENT, CheckoutCb(action="privacy"))
    await h.send(CLIENT, "Ева")
    await h.send(CLIENT, "557692377")
    await h.click(CLIENT, CheckoutCb(action="pickup"))
    await h.click(CLIENT, CheckoutCb(action="skip"))
    async with h.maker() as s:
        order = await s.scalar(select(Order))
    assert order.total_cents == 2000
    await h.time_passes()

    # Шеф меняет цену и применяет к заказам.
    await h.click(OWNER, FieldCb(entity="item", obj_id=item.id, field="price_cents"))
    await h.send(OWNER, "12")
    await h.click(OWNER, ItemCb(action="price_all", item_id=item.id, value=1200))
    async with h.maker() as s:
        assert (await s.get(Order, order.id)).total_cents == 2400
    assert any("новый итог" in t for t in h.fake.texts())

    # Обновить пост в группе.
    await h.click(OWNER, IssueCb(action="update_post", issue_id=issue.id))

    # Позиция от шефа.
    await h.click(OWNER, AOrderCb(action="extra", order_id=order.id))
    await h.send(OWNER, "Наливка")
    await h.send(OWNER, "1")
    await h.send(OWNER, "8")
    async with h.maker() as s:
        assert (await s.get(Order, order.id)).total_cents == 2400 + 800

    # Дополнительные блюда — только после закрытия приёма (пока лавка открыта — заказывают из неё).
    await h.click(OWNER, IssueCb(action="leftovers_from", issue_id=issue.id, order_id=order.id))
    assert any("после закрытия приёма" in t for t in h.fake.texts())

    # Снять блюдо с продажи — клиент получает уведомление.
    await h.click(OWNER, ItemCb(action="off", item_id=item.id))
    assert any("закончилось" in t for t in h.fake.texts())

    # Приглашение нового админа.
    await h.click(OWNER, AdminsCb(action="invite"))
    async with h.maker() as s:
        invite = await s.scalar(select(AdminInvite))
    await h.send(77, f"/start admin_{invite.token}")
    async with h.maker() as s:
        assert await admin_service.get_admin(s, 77) is not None
    # Повторно ссылка не работает.
    await h.send(78, f"/start admin_{invite.token}")
    async with h.maker() as s:
        assert await admin_service.get_admin(s, 78) is None

    # Экраны админки открываются без ошибок — в том числе по кнопке
    # под фото (регрессия: «← Каталог» под карточкой блюда с фото падал).
    for section in ("home", "issues", "archive", "catalog", "archived", "settings", "admins", "notify"):
        await h.click(OWNER, AdmCb(section=section))
        await h.click(OWNER, AdmCb(section=section), photo=True)



async def test_setup_wizard(harness):
    """Мастер первой настройки: группа → контакт → самовывоз, чек-лист сворачивается."""
    from culinary_bot.bot.callbacks import SetupCb

    h = harness
    await h.send(OWNER, "/admin")
    assert any("Готовность лавки" in t for t in h.fake.texts())
    assert any("ещё не настроена" in t for t in h.fake.texts())

    await h.click(OWNER, SetupCb(action="step", value="group"))
    await h.send(OWNER, "/connect", chat_id=GROUP)
    assert any("подключена ✅" in t for t in h.fake.texts())
    await h.click(OWNER, SetupCb(action="step", value="contact"))
    await h.send(OWNER, "шеф")  # не username — бот переспросит
    await h.send(OWNER, "@chef_anton")
    await h.click(OWNER, SetupCb(action="pickup_yes"))
    await h.send(OWNER, "Будва, ул. Морская 5")
    assert any("Готово, основное настроено" in t for t in h.fake.texts())

    # Ещё нет блюд и выпусков — чек-лист пока виден.
    await h.send(OWNER, "/admin")
    assert "Готовность лавки" in h.fake.texts()[-1]

    # Смена группы: /connect в другой группе заменяет старую.
    await h.send(OWNER, "/connect", chat_id=GROUP - 1)
    assert any("Группа заменена" in t for t in h.fake.texts())

    # Клиент: «✉️ Написать шефу» ведёт на контакт.
    await h.send(CLIENT, "✉️ Написать шефу")
    assert h.fake.calls[-1].reply_markup.inline_keyboard[0][0].url == "https://t.me/chef_anton"


async def test_reorder_adds_to_order(harness, monkeypatch):
    """
    Дозаказ = «добавить к своему заказу»: видно, что уже заказано, итог считается
    вместе, данные не спрашиваются, шефу — «✏️ Изменение заказа», в «Моих
    заказах» — одна карточка, «Отменить» отменяет всё.
    """
    from culinary_bot.services import geocode

    async def fake_reverse(lat, lon):
        return "Медитеранска 5, Будва"

    monkeypatch.setattr(geocode, "reverse", fake_reverse)
    h = harness
    await h.click(OWNER, DishCb(action="new"))
    await h.send(OWNER, "Суп")
    for _ in range(4):
        await h.click(OWNER, DishCb(action="skip"))
    await h.send(OWNER, "10")
    await h.click(OWNER, DishCb(action="skip"))
    await h.click(OWNER, IssueCb(action="new"))
    await h.send(OWNER, "Выпуск")
    await h.click(OWNER, IssueCb(action="view", issue_id=1))
    await h.click(OWNER, IssueCb(action="add_dish", issue_id=1, dish_id=1))
    await h.send(OWNER, "/connect", chat_id=GROUP)
    await h.click(OWNER, IssueCb(action="publish_yes", issue_id=1))

    # Первый заказ: 2 супа, адрес точкой — адрес подставился по карте.
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=1))
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=1))
    await h.click(CLIENT, CheckoutCb(action="list"))
    await h.click(CLIENT, ListCb(action="next"))
    await h.click(CLIENT, CheckoutCb(action="confirm"))
    await h.click(CLIENT, CheckoutCb(action="privacy"))
    await h.send(CLIENT, "Ева")
    await h.send(CLIENT, "557692377")
    await h.click(CLIENT, CheckoutCb(action="delivery"))
    await h.location(CLIENT, 42.28, 18.84)
    assert "Похоже, это" in h.fake.texts()[-2]
    await h.send(CLIENT, "подъезд 2")
    await h.click(CLIENT, CheckoutCb(action="skip"))
    await h.time_passes()
    async with h.maker() as s:
        first = await s.scalar(select(Order))
        assert first.address == "Медитеранска 5, Будва" and first.address_note == "подъезд 2"

    # Дозаказ: карточка показывает «в заказе 2», «Итого» — всё вместе.
    await h.send(CLIENT, "🍽 Меню")
    assert "Уже в заказе: 2" in h.fake.texts()[-1]
    labels = [b.text for row in h.fake.calls[-1].reply_markup.inline_keyboard for b in row]
    assert "Добавить: 0" in labels and "◀ Пред." in labels and "1 из 1" in labels
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=1))
    await h.click(CLIENT, CheckoutCb(action="list"))
    await h.click(CLIENT, ListCb(action="next"))
    summary = h.fake.texts()[-1]
    assert "Уже заказано" in summary and "Суп × 3" in summary and "30 €" in summary
    await h.click(CLIENT, CheckoutCb(action="add_to", rid=0))  # «Завершить заказ» — данные не спрашиваются
    assert "Комментарий к добавке" in h.fake.texts()[-1]
    await h.click(CLIENT, CheckoutCb(action="skip"))
    assert "Добавлено к заказу" in h.fake.texts()[-1]
    await h.time_passes()
    # Добавка — тоже изменение: сводкой «было → стало» через 10 минут.
    assert any("Изменение заказа" in t and "Суп 2 → 3" in t and "30 €" in t for t in h.fake.texts())

    # «Мои заказы» — одна карточка с итогом; отмена — целиком.
    await h.send(CLIENT, "🧾 Мои заказы")
    assert "Суп × 3" in h.fake.texts()[-1]
    async with h.maker() as s:
        last = (await s.scalars(select(Order).order_by(Order.id.desc()))).first()
    await h.click(CLIENT, MyOrderCb(action="cancel_yes", order_id=last.id))
    async with h.maker() as s:
        assert all(o.status == OrderStatus.CANCELLED for o in await s.scalars(select(Order)))



async def test_gift_order(harness):
    """
    Заказ другому получателю: свой заказ + подарок Маше (адрес текстом, потом точка),
    платит получатель; в таблице подарок рядом с заказчиком; объявление — одно
    сообщение со всеми заказами; дозаказ предлагает выбрать, куда добавить.
    """
    from io import BytesIO

    from openpyxl import load_workbook

    from culinary_bot.db.models import Recipient
    from culinary_bot.services import orders as order_service
    from culinary_bot.services.export import build_issue_workbook

    h = harness
    await h.click(OWNER, DishCb(action="new"))
    await h.send(OWNER, "Суп")
    for _ in range(4):
        await h.click(OWNER, DishCb(action="skip"))
    await h.send(OWNER, "10")
    await h.click(OWNER, DishCb(action="skip"))
    await h.click(OWNER, IssueCb(action="new"))
    await h.send(OWNER, "Выпуск")
    await h.click(OWNER, IssueCb(action="view", issue_id=1))
    await h.click(OWNER, IssueCb(action="add_dish", issue_id=1, dish_id=1))
    await h.send(OWNER, "/connect", chat_id=GROUP)
    await h.click(OWNER, IssueCb(action="publish_yes", issue_id=1))

    # Свой заказ: адрес текстом, точку пропускаем.
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=1))
    await h.click(CLIENT, CheckoutCb(action="list"))
    await h.click(CLIENT, ListCb(action="next"))
    await h.click(CLIENT, CheckoutCb(action="confirm"))
    await h.click(CLIENT, CheckoutCb(action="privacy"))
    await h.send(CLIENT, "Ева")
    await h.send(CLIENT, "557692377")
    await h.click(CLIENT, CheckoutCb(action="delivery"))
    await h.send(CLIENT, "Будва, Морская 1")
    assert "Поставьте точку на карте" in h.fake.texts()[-1]
    await h.click(CLIENT, CheckoutCb(action="skip_point"))
    assert "Как найти" in h.fake.texts()[-1]  # «Как найти» — и при адресе текстом
    await h.send(CLIENT, "синие ворота")
    await h.click(CLIENT, CheckoutCb(action="skip"))

    # Подарок Маше: «Итого» предлагает выбор — к своему или другому получателю.
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=1))
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=1))
    await h.click(CLIENT, CheckoutCb(action="list"))
    await h.click(CLIENT, ListCb(action="next"))
    await h.click(CLIENT, CheckoutCb(action="gift"))
    await h.send(CLIENT, "Маша")
    await h.send(CLIENT, "+382 67 111 222")
    await h.send(CLIENT, "Котор, Доброта 5")
    await h.location(CLIENT, 42.45, 18.76)  # точка после текстового адреса
    await h.click(CLIENT, CheckoutCb(action="skip_note"))
    assert "Кто платит" in h.fake.texts()[-1]
    await h.click(CLIENT, CheckoutCb(action="payer_rec"))
    await h.click(CLIENT, CheckoutCb(action="skip"))
    assert any("Заказ получателю Маша принят" in t for t in h.fake.texts())

    async with h.maker() as s:
        rec = await s.scalar(select(Recipient))
        assert rec.name == "Маша" and rec.latitude == 42.45 and rec.address == "Котор, Доброта 5"
        orders = list(await s.scalars(select(Order).order_by(Order.id)))
        gift = orders[-1]
        assert gift.recipient_id == rec.id and gift.payer == "recipient" and gift.address == "Котор, Доброта 5"

    # Другой клиент заказывает между ними, потом Ева дозаказывает Маше.
    await h.click(3, CardCb(action="plus", index=0, item_id=1))
    await h.click(3, CheckoutCb(action="list"))
    await h.click(3, ListCb(action="next"))
    await h.click(3, CheckoutCb(action="confirm"))
    await h.click(3, CheckoutCb(action="privacy"))
    await h.send(3, "Иван")
    await h.send(3, "555123456")
    await h.click(3, CheckoutCb(action="pickup"))
    await h.click(3, CheckoutCb(action="skip"))

    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=1))
    await h.click(CLIENT, CheckoutCb(action="list"))
    await h.click(CLIENT, ListCb(action="next"))
    # Заказов два (себе и Маше) — сначала только «Куда добавить?», без «Уже заказано».
    where_call = [c for c in h.fake.calls if "Куда добавить" in (getattr(c, "text", "") or "")][-1]
    assert "Уже заказано" not in where_call.text
    labels = [b.text for row in where_call.reply_markup.inline_keyboard for b in row]
    assert any("получателю: Маша" in t for t in labels) and any("К моему заказу" in t for t in labels)
    await h.click(CLIENT, CheckoutCb(action="pick_to", rid=rec.id))
    assert "Уже заказано" in h.fake.texts()[-1] and "Маша" in h.fake.texts()[-1]
    await h.click(CLIENT, CheckoutCb(action="add_to", rid=rec.id))
    await h.click(CLIENT, CheckoutCb(action="skip"))
    await h.time_passes()

    # Таблица: Ева, Ева → Маша, Иван (подарок рядом с заказчиком).
    async with h.maker() as s:
        issue = await s.get(Issue, 1)
        content = build_issue_workbook(issue, await order_service.issue_orders(s, issue))
    ws = load_workbook(BytesIO(content))["Производство"]
    headers = [ws.cell(row=1, column=c).value.split("\n")[0] for c in range(5, 8)]
    assert headers == ["Ева", "Ева → Маша 🎁", "Иван"]
    assert ws.cell(row=2, column=6).value == 3  # Маше: 2 + дозаказ 1

    # Объявление выдачи — одно сообщение Еве с обоими заказами.
    await h.click(OWNER, IssueCb(action="close_yes", issue_id=1))
    await h.click(OWNER, IssueCb(action="announce", issue_id=1))
    await h.send(OWNER, "Развожу во вторник")
    await h.send(OWNER, "Забрать в среду")
    await h.click(OWNER, IssueCb(action="announce_yes", issue_id=1))
    to_eva = [c.text for c in h.fake.calls if getattr(c, "chat_id", None) == CLIENT and "Развожу во вторник" in (getattr(c, "text", "") or "")]
    assert len(to_eva) == 1
    assert "Ваш заказ" in to_eva[0] and "Заказ получателю: Маша" in to_eva[0] and "Оплачивает получатель" in to_eva[0]
    assert "К оплате вами: 10 €" in to_eva[0]


async def test_stock_flow(harness):
    """
    «🧺 Блюда вне лавки»: шеф выставляет капусту (2 банки), клиент бронирует,
    оформляет отдельно; второй клиент добавляет к заказу в лавке; шеф сообщает
    всем и отмечает «все отданы».
    """
    from culinary_bot.bot.callbacks import AdmCb, StockCb
    from culinary_bot.db.models import IssueItem, IssueKind

    h = harness
    await h.click(OWNER, DishCb(action="new"))
    await h.send(OWNER, "Капуста")
    for _ in range(4):
        await h.click(OWNER, DishCb(action="skip"))
    await h.send(OWNER, "6")
    await h.click(OWNER, DishCb(action="skip"))
    await h.send(OWNER, "/connect", chat_id=GROUP)

    # Пусто — «всё разобрали» (старая подпись кнопки тоже работает).
    await h.send(CLIENT, "🧺 В наличии")
    assert "всё разобрали" in h.fake.texts()[-1]

    await h.click(OWNER, AdmCb(section="stock"))
    async with h.maker() as s:
        stock = await s.scalar(select(Issue).where(Issue.kind == IssueKind.STOCK))
    await h.click(OWNER, IssueCb(action="stock_add", issue_id=stock.id))
    await h.click(OWNER, IssueCb(action="stock_dish", issue_id=stock.id, dish_id=1))
    await h.send(OWNER, "2")
    await h.click(OWNER, IssueCb(action="stock_post", issue_id=stock.id))
    assert any("Осталось: 2" in t for t in h.fake.texts())
    async with h.maker() as s:
        item = await s.scalar(select(IssueItem).where(IssueItem.issue_id == stock.id))

    # Клиент: 2 банки, третья не даётся.
    await h.send(CLIENT, "/start stock")
    await h.click(CLIENT, StockCb(action="plus", item_id=item.id))
    await h.click(CLIENT, StockCb(action="plus", item_id=item.id))
    await h.click(3, StockCb(action="plus", item_id=item.id))
    assert any("всё разобрали" in (getattr(c, "text", "") or "") for c in h.fake.calls[-3:])
    await h.click(CLIENT, StockCb(action="minus", item_id=item.id))  # одну вернул

    # Отдельный заказ (лавки нет): данные → комментарий.
    await h.click(CLIENT, StockCb(action="checkout"))
    await h.click(CLIENT, CheckoutCb(action="privacy"))
    await h.send(CLIENT, "Ева")
    await h.send(CLIENT, "557692377")
    await h.click(CLIENT, CheckoutCb(action="pickup"))
    await h.click(CLIENT, CheckoutCb(action="skip"))
    assert "Шеф напишет, когда будет готово" in h.fake.texts()[-1]
    async with h.maker() as s:
        order = await s.scalar(select(Order).where(Order.issue_id == stock.id))
        assert order.total_cents == 600
        assert (await s.get(IssueItem, item.id)).stock_left == 1

    # Второй клиент: лавка с его заказом → «Куда добавить?» → к заказу в лавке.
    await h.click(OWNER, IssueCb(action="new"))
    await h.send(OWNER, "Лавка")
    async with h.maker() as s:
        lavka = await s.scalar(select(Issue).where(Issue.kind == IssueKind.LAVKA))
    await h.click(OWNER, IssueCb(action="view", issue_id=lavka.id))
    await h.click(OWNER, IssueCb(action="add_dish", issue_id=lavka.id, dish_id=1))
    await h.click(OWNER, IssueCb(action="publish_yes", issue_id=lavka.id))
    async with h.maker() as s:
        lavka_item = (await s.get(Issue, lavka.id)).items[0]
    await h.click(3, CardCb(action="plus", index=0, item_id=lavka_item.id))
    await h.click(3, CheckoutCb(action="list"))
    await h.click(3, ListCb(action="next"))
    await h.click(3, CheckoutCb(action="confirm"))
    await h.click(3, CheckoutCb(action="privacy"))
    await h.send(3, "Иван")
    await h.send(3, "555123456")
    await h.click(3, CheckoutCb(action="pickup"))
    await h.click(3, CheckoutCb(action="skip"))
    await h.click(3, StockCb(action="plus", item_id=item.id))
    await h.click(3, StockCb(action="checkout"))
    assert "Куда добавить" in h.fake.texts()[-1] and "вместе с доставкой лавки" in h.fake.texts()[-1]
    async with h.maker() as s:
        ivan_order = await s.scalar(select(Order).where(Order.issue_id == lavka.id))
    await h.click(3, StockCb(action="pick", order_id=ivan_order.id))
    assert "Уже заказано" in h.fake.texts()[-1]
    await h.click(3, StockCb(action="to", order_id=ivan_order.id))
    await h.click(3, CheckoutCb(action="skip"))
    assert "Добавлено к заказу" in h.fake.texts()[-1]
    # Чужой заказ выбрать нельзя.
    await h.click(CLIENT, StockCb(action="pick", order_id=ivan_order.id))
    assert any("уже нельзя добавить" in (getattr(c, "text", "") or "") for c in h.fake.calls[-2:])
    async with h.maker() as s:
        parts = list(await s.scalars(select(Order).where(Order.issue_id == lavka.id)))
        assert len(parts) == 2 and (await s.get(IssueItem, item.id)).stock_left == 0

    # Главный экран админки напоминает о неотданных заказах вне лавки.
    await h.send(OWNER, "/admin")
    assert any("Вне лавки: 1 заказ" in t for t in h.fake.texts()[-3:])

    # Объявление выдачи по лавке → напоминание о заказах вне лавки.
    await h.click(OWNER, IssueCb(action="close_yes", issue_id=lavka.id))
    await h.click(OWNER, IssueCb(action="announce", issue_id=lavka.id))
    await h.send(OWNER, "Забрать в среду")
    await h.click(OWNER, IssueCb(action="announce_yes", issue_id=lavka.id))
    assert any("заказ(ов) вне лавки — это сообщение им не пришло" in t for t in h.fake.texts())

    # Шеф: сообщить всем с заказами вне лавки и отметить отданными.
    await h.click(OWNER, IssueCb(action="stock_notify", issue_id=stock.id))
    await h.send(OWNER, "Капуста готова, завтра развожу")
    assert any("Капуста готова" in t and "К оплате: 6 €" in t for t in h.fake.texts())
    await h.click(OWNER, IssueCb(action="excel", issue_id=stock.id))
    await h.click(OWNER, IssueCb(action="stock_done_yes", issue_id=stock.id))
    async with h.maker() as s:
        assert (await s.get(Order, order.id)).status == OrderStatus.DELIVERED



async def test_stock_gift_goes_with_lavka(harness):
    """«🎁 Другому получателю» из «Вне лавки» при заказе в лавке — новый заказ получателю в лавке."""
    from culinary_bot.bot.callbacks import StockCb
    from culinary_bot.db.models import IssueKind
    from culinary_bot.services import cart as cart_service
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import customers as customer_service
    from culinary_bot.services import issues as issue_service
    from culinary_bot.services import orders as order_service

    h = harness
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Суп", price_cents=1000)
        jam = await catalog_service.create_dish(s, name="Варенье", price_cents=500)
        lavka = await issue_service.create_draft(s, "Лавка")
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.open_issue(s, lavka)
        stock = await issue_service.get_stock_issue(s)
        jam_item = await issue_service.add_stock_dish(s, stock, jam, 5)
        eva = await customer_service.get_or_create(s, CLIENT, "eva")
        customer_service.save_contact(eva, name="Ева", phone="555123456", delivery_type="delivery", address="Будва 1")
        eva.privacy_accepted = True
        await cart_service.change_quantity(s, eva, lavka.items[0], +1)
        await order_service.place_order(s, eva, lavka, comment=None)
        await s.commit()
        jam_id, lavka_id = jam_item.id, lavka.id

    # В меню лавки есть переход «🧺 Ещё вне лавки».
    await h.send(CLIENT, "🍽 Меню лавки")
    labels = [b.text for row in h.fake.calls[-1].reply_markup.inline_keyboard for b in row]
    assert "🧺 Ещё вне лавки →" in labels

    await h.click(CLIENT, StockCb(action="open"))
    assert "приедет вместе с ним" in h.fake.texts()[-1]
    await h.click(CLIENT, StockCb(action="plus", item_id=jam_id))
    await h.click(CLIENT, StockCb(action="checkout"))
    await h.click(CLIENT, StockCb(action="gift"))
    await h.send(CLIENT, "Маша")
    await h.send(CLIENT, "+382 67 111 222")
    await h.send(CLIENT, "Котор 5")
    await h.click(CLIENT, CheckoutCb(action="skip_point"))
    await h.click(CLIENT, CheckoutCb(action="skip_note"))
    await h.click(CLIENT, CheckoutCb(action="payer_me"))
    await h.click(CLIENT, CheckoutCb(action="skip"))
    assert "Приедет вместе с доставкой лавки" in h.fake.texts()[-1]
    async with h.maker() as s:
        gift = (await s.scalars(select(Order).order_by(Order.id.desc()))).first()
        assert gift.issue_id == lavka_id and gift.recipient_id is not None
        assert gift.issue.kind == IssueKind.LAVKA



async def test_long_lists(harness):
    """
    Длинные списки (решение от 26.11): 30 блюд в лавке, 40 в каталоге, 40 заказов —
    ни один экран не превышает лимит Telegram в 100 кнопок; есть страницы,
    «📋 Весь список», недавние, поиск по составу и фильтр заказов.
    """
    from culinary_bot.bot.callbacks import AdmCb, PickCb
    from culinary_bot.db.models import DeliveryType
    from culinary_bot.services import cart as cart_service
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import customers as customer_service
    from culinary_bot.services import issues as issue_service
    from culinary_bot.services import orders as order_service

    h = harness
    async with h.maker() as s:
        dishes = []
        for i in range(40):
            composition = "курица, орехи, специи" if i == 7 else None
            dishes.append(await catalog_service.create_dish(s, name=f"Блюдо {i:02d}", price_cents=1000, composition=composition))
        lavka = await issue_service.create_draft(s, "Большая лавка")
        for d in dishes[:30]:
            await issue_service.add_dish_to_issue(s, lavka, d)
        await issue_service.open_issue(s, lavka)
        for n in range(40):
            c = await customer_service.get_or_create(s, 1000 + n, None)
            customer_service.save_contact(c, name=f"К{n}", phone="555123456", delivery_type=DeliveryType.PICKUP, address=None)
            await cart_service.change_quantity(s, c, lavka.items[0], +1)
            o = await order_service.place_order(s, c, lavka, comment=None)
            if n < 10:
                order_service.mark_delivered(o)
        await s.commit()
        lavka_id = lavka.id

    # Клиент: карусель с «📋 Весь список», список страницами.
    await h.send(CLIENT, "🍽 Меню лавки")
    labels = [b.text for row in h.fake.calls[-1].reply_markup.inline_keyboard for b in row]
    assert "📋 Весь список (30)" in labels
    await h.click(CLIENT, CheckoutCb(action="list"))
    labels = [b.text for row in h.fake.calls[-2].reply_markup.inline_keyboard for b in row]
    assert "1/3" in labels
    await h.click(CLIENT, ListCb(action="page", page=2))
    await h.click(CLIENT, ListCb(action="plus", item_id=30, page=2))

    # Шеф: каталог страницами, недавние, поиск по составу.
    await h.click(OWNER, AdmCb(section="catalog"))
    catalog_call = [c for c in h.fake.calls if "Каталог блюд" in (getattr(c, "text", "") or "")][-1]
    labels = [b.text for row in catalog_call.reply_markup.inline_keyboard for b in row]
    assert any(t.startswith("🕘") for t in labels) and "🔍 Найти" in labels
    await h.click(OWNER, PickCb(mode="cat", action="search"))
    await h.send(OWNER, "Курица")
    result = h.fake.calls[-1]
    labels = [b.text for row in result.reply_markup.inline_keyboard for b in row]
    assert any("Блюдо 07" in t and "состав" in t for t in labels)
    await h.click(OWNER, PickCb(mode="lavka", issue_id=lavka_id, page=1))

    # Заказы: по умолчанию неотданные (30), страницами; «Показать все» — 40.
    await h.click(OWNER, IssueCb(action="orders", issue_id=lavka_id))
    assert "Неотданные: 30 из 40" in h.fake.texts()[-1]
    await h.click(OWNER, IssueCb(action="orders", issue_id=lavka_id, page=1))
    await h.click(OWNER, IssueCb(action="orders", issue_id=lavka_id, show_all=1))
    assert "Все: 40" in h.fake.texts()[-1]

    # Дополнительные блюда при 30 блюдах — страницами (доступны после закрытия приёма).
    async with h.maker() as s:
        await issue_service.close_issue(s, await issue_service.get_issue(s, lavka_id))
        await s.commit()
    await h.click(OWNER, IssueCb(action="leftovers", issue_id=lavka_id))
    from culinary_bot.bot.callbacks import LeftCb

    await h.click(OWNER, LeftCb(action="page", page=2))



async def test_extra_dishes(harness):
    """
    Решения от 26.11: проверка цены при добавлении блюда в выпуск, новое блюдо
    с фото (клиенту и ответом на пост в группе), «➕ Дополнительные блюда»
    через «вне лавки», вопрос при завершении, «Сообщить о готовности заказов».
    """
    from aiogram.methods import SendPhoto

    from culinary_bot.bot.callbacks import ExtraCb, LeftCb, StockCb
    from culinary_bot.db.models import Dish, IssueItem
    from culinary_bot.services import cart as cart_service
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import customers as customer_service
    from culinary_bot.services import issues as issue_service
    from culinary_bot.services import orders as order_service

    h = harness
    await h.send(OWNER, "/connect", chat_id=GROUP)
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Суп", price_cents=1000)
        salad = await catalog_service.create_dish(s, name="Салат", price_cents=1200, photo_file_id="PHOTO_SALAD")
        lavka = await issue_service.create_draft(s, "Лавка")
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.open_issue(s, lavka)
        lavka.group_text_message_id = 777  # как будто пост уже опубликован
        eva = await customer_service.get_or_create(s, CLIENT, "eva")
        customer_service.save_contact(eva, name="Ева", phone="555123456", delivery_type="delivery", address="Будва 1")
        eva.privacy_accepted = True
        await cart_service.change_quantity(s, eva, lavka.items[0], +1)
        eva_order = await order_service.place_order(s, eva, lavka, comment=None)
        await s.commit()
        lavka_id, salad_id, eva_order_id = lavka.id, salad.id, eva_order.id

    # 1. Выбор блюда → «Цена — верно?» → исправить → цена в каталоге и в выпуске.
    await h.click(OWNER, IssueCb(action="pick_dish", issue_id=lavka_id, dish_id=salad_id))
    assert "— верно?" in h.fake.texts()[-1]
    await h.click(OWNER, IssueCb(action="fix_price", issue_id=lavka_id, dish_id=salad_id))
    await h.send(OWNER, "abc")  # не число — переспросит, а не упадёт
    await h.send(OWNER, "13")
    async with h.maker() as s:
        assert (await s.get(Dish, salad_id)).price_cents == 1300
        lavka = await issue_service.get_issue(s, lavka_id)
        salad_item = next(i for i in lavka.items if i.dish_id == salad_id)
        assert salad_item.price_cents == 1300
        salad_item_id = salad_item.id

    # 2. Новое блюдо — клиенту с фото, в группу — ответом на пост, с фото.
    photos = [c for c in h.fake.calls if isinstance(c, SendPhoto) and c.photo == "PHOTO_SALAD"]
    assert any(c.chat_id == CLIENT and "добавили новое блюдо" in c.caption for c in photos)
    assert any(c.chat_id == GROUP and c.reply_to_message_id == 777 and "Новое в лавке" in c.caption for c in photos)

    # 3. Пока приём открыт — дополнительных блюд нет; закрыли — есть.
    await h.click(OWNER, IssueCb(action="leftovers", issue_id=lavka_id))
    assert "после закрытия приёма" in h.fake.texts()[-1]
    async with h.maker() as s:
        await issue_service.close_issue(s, await issue_service.get_issue(s, lavka_id))
        await s.commit()
    await h.click(OWNER, IssueCb(action="leftovers", issue_id=lavka_id))
    await h.click(OWNER, LeftCb(action="plus", item_id=salad_item_id))
    await h.click(OWNER, LeftCb(action="plus", item_id=salad_item_id))
    await h.click(OWNER, LeftCb(action="publish"))
    post = [c for c in h.fake.calls if "дополнительные блюда" in (getattr(c, "text", "") or "")][-1]
    assert post.chat_id == GROUP and "осталось 2" in post.text
    assert post.reply_markup.inline_keyboard[0][0].url.endswith("start=stock")
    async with h.maker() as s:
        stock = await issue_service.find_stock_issue(s)
        extra = next(i for i in stock.items if i.dish_id == salad_id)
        assert extra.stock_left == 2 and extra.price_cents == 1300 and extra.extra_from_issue_id == lavka_id
        extra_id, stock_id = extra.id, stock.id

    # 4. Клиент заказывает дополнительное блюдо — оно прицепляется к его заказу лавки.
    await h.click(CLIENT, StockCb(action="open"))
    await h.click(CLIENT, StockCb(action="plus", item_id=extra_id))
    await h.click(CLIENT, StockCb(action="checkout"))
    await h.click(CLIENT, StockCb(action="pick", order_id=eva_order_id))
    await h.click(CLIENT, StockCb(action="to", order_id=eva_order_id))
    await h.click(CLIENT, CheckoutCb(action="skip"))
    assert "Добавлено к заказу" in h.fake.texts()[-1]

    # 5. «Сообщить о готовности заказов»: отдельных нет — бот объясняет, что едут с лавкой.
    await h.click(OWNER, IssueCb(action="stock_notify", issue_id=stock_id))
    assert "едут с лавкой" in h.fake.texts()[-1]

    # 6. Завершить выпуск → вопрос про неразобранное → «Выбрать» → «Убрать».
    await h.click(OWNER, IssueCb(action="finish_yes", issue_id=lavka_id))
    assert any("Остались дополнительные блюда" in t and "Салат — 1" in t for t in h.fake.texts())
    await h.click(OWNER, ExtraCb(action="choose", issue_id=lavka_id))
    await h.click(OWNER, ExtraCb(action="drop", issue_id=lavka_id, item_id=extra_id))
    assert "Готово" in h.fake.texts()[-1]
    async with h.maker() as s:
        extra = await s.get(IssueItem, extra_id)
        assert not extra.is_active and extra.stock_left == 0


async def test_cancelled_portions_and_chef_keyboard(harness):
    """
    Решения от 28.11: порции из отменённых заказов (и до закрытия приёма)
    подставляются в «➕ Дополнительные блюда» один раз; отмена шефом при
    закрытой лавке — «Освободились порции»; кнопка в уведомлении об отмене
    клиентом — только при закрытой лавке; режимы клавиатуры; чек-лист уведомлений.
    """
    from culinary_bot.bot.callbacks import AdminsCb, AOrderCb, LeftCb, MyOrderCb
    from culinary_bot.services import cart as cart_service
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import customers as customer_service
    from culinary_bot.services import issues as issue_service
    from culinary_bot.services import orders as order_service

    h = harness
    await h.send(OWNER, "/connect", chat_id=GROUP)
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Суп", price_cents=1000)
        lavka = await issue_service.create_draft(s, "Лавка")
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.open_issue(s, lavka)
        ids = []
        for tg, name, qty in ((CLIENT, "Ева", 2), (3, "Иван", 1)):
            c = await customer_service.get_or_create(s, tg, None)
            customer_service.save_contact(c, name=name, phone="555123456", delivery_type="pickup", address=None)
            for _ in range(qty):
                await cart_service.change_quantity(s, c, lavka.items[0], +1)
            ids.append((await order_service.place_order(s, c, lavka, comment=None)).id)
        await s.commit()
        lavka_id = lavka.id
    await h.time_passes()  # заказы подтверждены — шеф о них знает

    # Ева отменила, пока приём открыт: шефу — уведомление БЕЗ кнопки.
    await h.click(CLIENT, MyOrderCb(action="cancel_yes", order_id=ids[0]))
    note = [c for c in h.fake.calls if "отменён клиентом" in (getattr(c, "text", "") or "")][-1]
    assert note.reply_markup is None

    # Лавка закрыта, шеф отменяет заказ Ивана — «Освободились порции: Суп — 1».
    async with h.maker() as s:
        await issue_service.close_issue(s, await issue_service.get_issue(s, lavka_id))
        await s.commit()
    await h.click(OWNER, AOrderCb(action="cancel_yes", order_id=ids[1]))
    assert any("Освободились порции: Суп — 1" in t for t in h.fake.texts())

    # «➕ Дополнительные блюда» подставляет обе отмены (2 + 1), после публикации — больше нет.
    await h.click(OWNER, IssueCb(action="leftovers", issue_id=lavka_id))
    assert "Подставил из отменённых заказов: Суп — 3" in h.fake.texts()[-1]
    await h.click(OWNER, LeftCb(action="publish"))
    await h.click(OWNER, IssueCb(action="leftovers", issue_id=lavka_id))
    assert "Подставил" not in h.fake.texts()[-1]
    await h.click(OWNER, LeftCb(action="cancel"))

    # Режимы клавиатуры.
    def reply_buttons():
        call = [c for c in h.fake.calls if hasattr(getattr(c, "reply_markup", None), "keyboard")][-1]
        return [b.text for row in call.reply_markup.keyboard for b in row]

    await h.send(OWNER, "/start")
    assert "👀 Режим покупателя" in reply_buttons() and "🍽 Меню лавки" not in reply_buttons()
    await h.send(OWNER, "👀 Режим покупателя")
    assert "🍽 Меню лавки" in reply_buttons() and "👨‍🍳 Режим шефа" in reply_buttons()
    await h.send(OWNER, "👨‍🍳 Режим шефа")
    await h.send(OWNER, "📦 Выпуски")
    assert "Выпуски" in h.fake.texts()[-1]
    await h.send(OWNER, "/start menu")  # «Заказать» под постом — админ как покупатель
    assert "👨‍🍳 Режим шефа" in reply_buttons()
    await h.send(CLIENT, "/start")
    assert "🍽 Меню лавки" in reply_buttons() and "👨‍🍳 Режим шефа" not in reply_buttons()

    # Чек-лист: выключил себе уведомления — админка предупреждает.
    await h.click(OWNER, AdminsCb(action="notify_orders"))
    await h.send(OWNER, "/admin")
    assert any("о новых заказах никому не приходят" in t for t in h.fake.texts()[-3:])


async def test_package_29_11(harness):
    """
    Пакет 29.11: при правке поля бот показывает текущее значение с «📋 Скопировать»;
    после закрытия приёма — пост «ушла в работу» в группу; выход из «вне лавки»;
    «Как найти» — отдельная колонка в листе «Доставка».
    """
    import io

    from openpyxl import load_workbook

    from culinary_bot.bot.callbacks import FieldCb, StockCb
    from culinary_bot.services import cart as cart_service
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import customers as customer_service
    from culinary_bot.services import export as export_service
    from culinary_bot.services import issues as issue_service
    from culinary_bot.services import orders as order_service

    h = harness
    await h.send(OWNER, "/connect", chat_id=GROUP)
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Борщ с пампушками", price_cents=1050)
        jam = await catalog_service.create_dish(s, name="Варенье", price_cents=500)
        lavka = await issue_service.create_draft(s, "Лавка")
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.open_issue(s, lavka)
        stock = await issue_service.get_stock_issue(s)
        jam_item = await issue_service.add_stock_dish(s, stock, jam, 3)
        eva = await customer_service.get_or_create(s, CLIENT, "eva")
        customer_service.save_contact(
            eva, name="Ева", phone="555123456", delivery_type="delivery", address="Будва 1", address_note="синие ворота"
        )
        eva.privacy_accepted = True
        await cart_service.change_quantity(s, eva, lavka.items[0], +1)
        await order_service.place_order(s, eva, lavka, comment=None)
        await s.commit()
        soup_id, lavka_id, jam_id = soup.id, lavka.id, jam_item.id

    # Правка названия: текущее значение показано, кнопка копирует его.
    await h.click(OWNER, FieldCb(entity="dish", obj_id=soup_id, field="name"))
    call = h.fake.calls[-2]
    assert "Сейчас: <code>Борщ с пампушками</code>" in call.text
    assert call.reply_markup.inline_keyboard[0][0].copy_text.text == "Борщ с пампушками"
    await h.send(OWNER, "/cancel")
    await h.click(OWNER, FieldCb(entity="dish", obj_id=soup_id, field="price_cents"))
    assert "Сейчас: <code>10.5</code>" in h.fake.calls[-2].text
    await h.send(OWNER, "/cancel")

    # Закрытие приёма → предложение поста «ушла в работу» → пост в группе.
    await h.click(OWNER, IssueCb(action="close_yes", issue_id=lavka_id))
    assert "ушла в работу" in h.fake.texts()[-1]
    await h.click(OWNER, IssueCb(action="work_post", issue_id=lavka_id))
    await h.send(OWNER, "Приём закрыт, начинаю готовить! <3")
    post = [c for c in h.fake.calls if getattr(c, "chat_id", None) == GROUP and "начинаю готовить" in (getattr(c, "text", "") or "")]
    assert post and "&lt;3" in post[-1].text

    # «Вне лавки»: «Не сейчас» убирает кнопки, «✖ Закрыть» — напоминает про бронь.
    await h.click(CLIENT, StockCb(action="dismiss"))
    await h.click(CLIENT, StockCb(action="open"))
    labels = [b.text for row in h.fake.calls[-2].reply_markup.inline_keyboard for b in row]
    assert "✖ Закрыть" in labels
    await h.click(CLIENT, StockCb(action="plus", item_id=jam_id))
    await h.click(CLIENT, StockCb(action="close"))
    assert any("Корзина сохранится" in t for t in h.fake.texts()[-3:])

    # «Как найти» — своя колонка в листе «Доставка».
    async with h.maker() as s:
        issue = await issue_service.get_issue(s, lavka_id)
        data = export_service.build_issue_workbook(issue, await order_service.issue_orders(s, issue, include_cancelled=False))
    ws = load_workbook(io.BytesIO(data))["Доставка"]
    headers = [c.value for c in ws[1]]
    assert headers[6] == "Как найти" and ws.cell(row=2, column=7).value == "синие ворота"


async def test_help_developer_contact(harness, monkeypatch):
    """
    «⚙️ Настройки» клиента: мои данные, «🛠 Помощь с ботом» (только если задан
    контакт разработчика в .env) и «🗑 Удалить мои данные»; /help — то же сообщение.
    """
    from culinary_bot.bot.callbacks import ProfileCb
    from culinary_bot.config import settings

    h = harness

    def labels():
        return [b.text for row in h.fake.calls[-1].reply_markup.inline_keyboard for b in row]

    await h.send(CLIENT, "/start")
    keyboard = [b.text for row in h.fake.calls[-1].reply_markup.keyboard for b in row]
    assert "⚙️ Настройки" in keyboard and "👤 Мои данные" not in keyboard
    # 01.12: клавиатура сворачивается после нажатия и стала на ряд короче.
    assert h.fake.calls[-1].reply_markup.one_time_keyboard and "✉️ Написать шефу" not in keyboard
    await h.send(CLIENT, "/help")
    assert h.fake.calls[-1].reply_markup is None  # контакт не задан — кнопки нет
    await h.send(CLIENT, "⚙️ Настройки")
    assert "🛠 Помощь с ботом" not in labels() and "🗑 Удалить мои данные" in labels()

    monkeypatch.setattr(settings, "developer_contact", "@evg_dev")
    await h.send(CLIENT, "⚙️ Настройки")
    assert labels() == ["👤 Мои данные", "❓ Как заказать", "🛠 Помощь с ботом", "🗑 Удалить мои данные"]
    await h.click(CLIENT, ProfileCb(action="help"))
    assert h.fake.calls[-2].reply_markup.inline_keyboard[0][0].url == "https://t.me/evg_dev"
    await h.click(CLIENT, ProfileCb(action="data"))
    assert "Мои данные" in h.fake.texts()[-1]
    await h.click(CLIENT, ProfileCb(action="delete"))
    assert any("удал" in t.lower() for t in h.fake.texts()[-2:])
    await h.send(CLIENT, "👤 Мои данные")  # старая кнопка ещё работает
    assert "Мои данные" in h.fake.texts()[-1]


async def test_abandoned_carts_and_green_buttons(harness):
    """
    30.11: брошенная корзина — автоматическое напоминание один раз (новое — только
    после новой правки); шеф видит «🛒 Незавершённые заказы» и может напомнить сам
    (с вопросом, если напоминали меньше часа назад). Кнопка «✅ Оформить заказ» — зелёная.
    """
    from aiogram.enums import ButtonStyle

    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import issues as issue_service

    h = harness
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Суп", price_cents=1000)
        lavka = await issue_service.create_draft(s, "Лавка")
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.open_issue(s, lavka)
        await s.commit()
        lavka_id, item_id = lavka.id, lavka.items[0].id

    await h.send(CLIENT, "🍽 Меню лавки")
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=item_id))
    green = [b for row in h.fake.calls[-2].reply_markup.inline_keyboard for b in row if b.text.startswith("✅ Оформить заказ")]
    assert green and green[0].style == ButtonStyle.SUCCESS

    # Автонапоминание: один раз, потом — только после новой правки корзины.
    assert await jobs.remind_abandoned_carts(h.bot, h.maker, minutes=0) == 1
    note = [c for c in h.fake.calls if "Вы собрали заказ" in (getattr(c, "text", "") or "")]
    assert note and note[-1].chat_id == CLIENT and "Суп × 1" in note[-1].text
    assert await jobs.remind_abandoned_carts(h.bot, h.maker, minutes=0) == 0
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=item_id))
    assert await jobs.remind_abandoned_carts(h.bot, h.maker, minutes=0) == 1

    # Шеф: строка в выпуске; в «📋 Заказы» — кнопка «🛒 Незавершённые (1)» первой строкой (01.12).
    await h.click(OWNER, IssueCb(action="view", issue_id=lavka_id))
    assert "Не завершили заказ: 1" in h.fake.texts()[-1]
    await h.click(OWNER, IssueCb(action="orders", issue_id=lavka_id))
    assert "не завершили: 1" in h.fake.texts()[-1]
    assert h.fake.calls[-2].reply_markup.inline_keyboard[0][0].text == "🛒 Незавершённые (1)"
    await h.click(OWNER, IssueCb(action="carts", issue_id=lavka_id))
    assert "Суп ×2" in h.fake.texts()[-1]
    await h.click(OWNER, IssueCb(action="carts_remind", issue_id=lavka_id))
    assert "меньше часа назад" in h.fake.texts()[-1]
    await h.click(OWNER, IssueCb(action="carts_remind_yes", issue_id=lavka_id))
    assert any("Шеф напоминает" in t for t in h.fake.texts())
    assert "Напомнили: 1 из 1" in h.fake.texts()[-1]


async def test_package_01_12(harness):
    """
    01.12: инструкция «Как заказать» перед первым меню (один раз) и из «⚙️ Настройки»;
    скрин инструкции в настройках шефа и пост в группу; #заказ / #вналичии под постами
    шефа; понятные кнопки карточки для новичка.
    """
    from aiogram.methods import SendPhoto

    from culinary_bot.bot.callbacks import ProfileCb, SetCb
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import issues as issue_service

    h = harness
    await h.send(OWNER, "/connect", chat_id=GROUP)
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Суп", price_cents=1000)
        lavka = await issue_service.create_draft(s, "Лавка")
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.open_issue(s, lavka)
        await s.commit()

    # Шеф загружает скрин: предпросмотр как у клиента → «Сохранить».
    await h.click(OWNER, SetCb(action="guide_photo"))
    await h.send_photo(OWNER, "скрин")
    assert any(isinstance(c, SendPhoto) and c.chat_id == OWNER and "Как заказать" in (c.caption or "") for c in h.fake.calls)
    await h.click(OWNER, SetCb(action="guide_save"))
    assert "Скрин сохранён" in h.fake.texts()[-1]

    # Новый клиент: сначала инструкция со скрином, сразу за ней меню с подсказкой.
    await h.send(CLIENT, "🍽 Меню лавки")
    guide = [c for c in h.fake.calls if isinstance(c, SendPhoto) and c.chat_id == CLIENT and "Как заказать" in (c.caption or "")]
    assert guide and "Ваш заказ принят" in guide[-1].caption
    card = h.fake.calls[-1]
    assert "сколько порций" in (card.text or card.caption)
    labels = [b.text for row in card.reply_markup.inline_keyboard for b in row]
    assert "0 порций" in labels and "След. ▶" in labels and "🛒 Корзина пуста — жмите +" in labels
    # Второй раз — без инструкции.
    before = len(guide)
    await h.send(CLIENT, "🍽 Меню лавки")
    again = [c for c in h.fake.calls if isinstance(c, SendPhoto) and c.chat_id == CLIENT and "Как заказать" in (c.caption or "")]
    assert len(again) == before
    # Из «⚙️ Настройки» — когда угодно, с кнопкой к меню.
    await h.click(CLIENT, ProfileCb(action="guide"))
    assert h.fake.calls[-2].reply_markup.inline_keyboard[0][0].text == "🍽 Перейти к меню"

    # Инструкция в группу — с кнопкой «Заказать».
    await h.click(OWNER, SetCb(action="guide_post"))
    post = [c for c in h.fake.calls if getattr(c, "chat_id", None) == GROUP and "Как заказать в боте" in (getattr(c, "caption", "") or "")]
    assert post and post[-1].reply_markup.inline_keyboard[0][0].url.endswith("start=menu")

    # #заказ от шефа — ответ с кнопкой; от клиента — тишина; #вналичии — «Вне лавки».
    calls = len(h.fake.calls)
    await h.send(CLIENT, "Хочу! #заказ", chat_id=GROUP)
    assert len(h.fake.calls) == calls
    await h.send(OWNER, "Котлетки на сковородке, ещё можно успеть 🔥\n#заказ", chat_id=GROUP)
    reply = h.fake.calls[-1]
    assert reply.chat_id == GROUP and (reply.reply_parameters is not None or getattr(reply, "reply_to_message_id", None))
    # Лавка на приёме одна — кнопка сразу в её меню (с 05.12: start=menu_<id>).
    assert "start=menu" in reply.reply_markup.inline_keyboard[0][0].url
    await h.send(OWNER, "Капуста готова #вналичии", chat_id=GROUP)
    assert h.fake.calls[-1].reply_markup.inline_keyboard[0][0].url.endswith("start=stock")


def last_screen(h):
    """Последнее сообщение с кнопками (после него обычно идёт answerCallbackQuery без текста)."""
    return [c for c in h.fake.calls if getattr(c, "reply_markup", None) is not None][-1]


async def test_package_05_12_contacts(harness):
    """
    05.12: меню «👤 Клиент» у шефа (ссылка на чат, если Telegram её пускает;
    сообщение через бота и ответ клиента; «Попросить связаться»; исправление
    данных) и мягкие проверки имени и телефона у клиента.
    """
    from culinary_bot.bot.callbacks import AOrderCb, ChefMsgCb, ProfileCb
    from culinary_bot.services import cart as cart_service
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import customers as customer_service
    from culinary_bot.services import issues as issue_service
    from culinary_bot.services import orders as order_service

    h = harness
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Уха Донская", price_cents=1000)
        lavka = await issue_service.create_draft(s, "Лавка")
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.open_issue(s, lavka)
        # Клиентка без ника вписала в имя сразу всё.
        nata = await customer_service.get_or_create(s, CLIENT, None)
        customer_service.save_contact(
            nata, name="Ирина +38268570910 Тиват", phone="68570910", delivery_type="delivery", address="Тиват"
        )
        nata.privacy_accepted = True
        await cart_service.change_quantity(s, nata, lavka.items[0], +2)
        order = await order_service.place_order(s, nata, lavka, comment=None)
        await s.commit()
        order_id = order.id

    # Карточка заказа: без ника — подсказка, вместо ссылки одна кнопка «👤 Клиент».
    await h.click(OWNER, AOrderCb(action="view", order_id=order_id))
    card = last_screen(h)
    assert "Ника нет" in card.text
    labels = [b.text for row in card.reply_markup.inline_keyboard for b in row]
    assert "👤 Клиент" in labels and "✉️ Написать клиенту" not in labels

    # Telegram пускает ссылку по ID — кнопка «💬» есть.
    await h.click(OWNER, AOrderCb(action="client", order_id=order_id))
    menu = last_screen(h)
    urls = [b.url for row in menu.reply_markup.inline_keyboard for b in row if b.url]
    assert urls == [f"tg://user?id={CLIENT}"]
    # Скрытый аккаунт — бот тихо показывает меню без «💬».
    h.fake.block_user_links = True
    await h.click(OWNER, AOrderCb(action="client", order_id=order_id))
    menu = last_screen(h)
    assert "аккаунт скрыт" in menu.text
    assert not [b for row in menu.reply_markup.inline_keyboard for b in row if b.url]

    # Сообщение через бота: клиенту — с составом заказа и кнопкой «Ответить».
    await h.click(OWNER, AOrderCb(action="msg", order_id=order_id))
    await h.send(OWNER, "Добрый день, напишите мне в личку")
    to_client = [c for c in h.fake.calls if getattr(c, "chat_id", None) == CLIENT][-1]
    assert "Сообщение от шефа" in to_client.text and "Уха Донская ×2" in to_client.text
    assert "Отправлено" in h.fake.texts()[-1]

    # Клиент отвечает — шефу приходит ответ с кнопкой «Ответить».
    await h.click(CLIENT, ChefMsgCb(action="reply", order_id=order_id))
    await h.send(CLIENT, "Мой номер +382 68 570 910")
    to_chef = [c for c in h.fake.calls if getattr(c, "chat_id", None) == OWNER][-1]
    assert "Ответ клиента" in to_chef.text and "+382 68 570 910" in to_chef.text
    assert to_chef.reply_markup.inline_keyboard[0][0].text == "✉️ Ответить"
    # Чужой заказ — нельзя.
    await h.click(3, ChefMsgCb(action="reply", order_id=order_id))
    assert any("не ваш" in (getattr(c, "text", "") or "") for c in h.fake.calls[-2:])

    # «Попросить связаться» — готовый текст клиенту.
    await h.click(OWNER, AOrderCb(action="ask_contact", order_id=order_id))
    to_client = [c for c in h.fake.calls if getattr(c, "chat_id", None) == CLIENT][-1]
    assert "не может с вами связаться" in to_client.text and "Уха Донская ×2" in to_client.text
    # Контакт шефа задан — «Написать шефу» открывает его личку с готовым черновиком.
    from urllib.parse import unquote

    from culinary_bot.services import settings as settings_service

    async with h.maker() as s:
        await settings_service.set_value(s, settings_service.CHEF_CONTACT, "chef_lavka")
        await s.commit()
    await h.click(OWNER, AOrderCb(action="ask_contact", order_id=order_id))
    to_client = [c for c in h.fake.calls if getattr(c, "chat_id", None) == CLIENT][-1]
    buttons = [b for row in to_client.reply_markup.inline_keyboard for b in row]
    assert len(buttons) == 1  # ник шефа есть — только «Написать шефу», без «Ответить через бота»
    url = buttons[0].url
    assert url.startswith("https://t.me/chef_lavka?text=")
    assert unquote(url.split("text=")[1]) == f"Добрый день, вы просили связаться по заказу №{order_id}: Уха Донская ×2"

    # Исправить имя: в заказе и в профиле.
    await h.click(OWNER, AOrderCb(action="fix_field", order_id=order_id, field="name"))
    await h.send(OWNER, "Ирина")
    assert any("Исправлено" in t for t in h.fake.texts()[-3:])
    async with h.maker() as s:
        order = await s.get(Order, order_id)
        assert order.name == "Ирина" and order.customer.name == "Ирина"

    # Клиент меняет данные: длинное имя — «Всё верно / Исправить», вводить второй раз не нужно.
    await h.click(CLIENT, ProfileCb(action="edit"))
    await h.send(CLIENT, "Ирина Глициновна Тиват 89")
    assert "не только имя" in h.fake.texts()[-1]
    await h.click(CLIENT, CheckoutCb(action="val_ok"))
    assert "+382 55 555 555" in h.fake.texts()[-1]
    # Короткий номер — переспрашиваем; «Исправить» — пишем заново.
    await h.send(CLIENT, "12345")
    assert "ошибка" in h.fake.texts()[-1]
    await h.click(CLIENT, CheckoutCb(action="val_fix"))
    assert "ещё раз" in h.fake.texts()[-1]
    await h.send(CLIENT, "+382 68 570 910")
    assert "ошибка" not in h.fake.texts()[-1]


async def test_package_05_12_special_lavka(harness):
    """
    05.12: особая лавка на приёме вместе с обычной: выбор лавки в меню,
    кнопка под постом ведёт в свою лавку, корзины раздельные, оформление
    идёт в выбранную лавку, блюда вне лавки к особой не прикрепляются.
    """
    from culinary_bot.bot.callbacks import LavkaCb
    from culinary_bot.services import ServiceError
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import customers as customer_service
    from culinary_bot.services import issues as issue_service
    from culinary_bot.services import orders as order_service

    h = harness
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Суп", price_cents=1000)
        duck = await catalog_service.create_dish(s, name="Утка", price_cents=3000)
        week = await issue_service.create_draft(s, "Недельная")
        await issue_service.add_dish_to_issue(s, week, soup)
        await issue_service.open_issue(s, week)
        ny = await issue_service.create_draft(s, "Новогодняя")
        await issue_service.add_dish_to_issue(s, ny, duck)
        # Вторая обычная — нельзя; особая — можно.
        with pytest.raises(ServiceError):
            await issue_service.open_issue(s, ny)
        issue_service.set_special(ny, True)
        await issue_service.open_issue(s, ny)
        with pytest.raises(ServiceError):
            issue_service.set_special(ny, False)  # уже не черновик
        eva = await customer_service.get_or_create(s, CLIENT, "eva")
        customer_service.save_contact(eva, name="Ева", phone="+382 67 111 222", delivery_type="pickup", address=None)
        eva.privacy_accepted = True
        eva.guide_seen_at = datetime.now(timezone.utc)
        await s.commit()
        week_id, ny_id, duck_item = week.id, ny.id, ny.items[0].id

    # «🍽 Меню» — сначала выбор лавки, обычная первой.
    await h.send(CLIENT, "🍽 Меню лавки")
    chooser = last_screen(h)
    assert "несколько лавок" in chooser.text
    assert [row[0].text for row in chooser.reply_markup.inline_keyboard] == ["Недельная", "⭐ Новогодняя"]

    # Выбрал новогоднюю — её меню; +1 утка, оформление идёт в неё.
    await h.click(CLIENT, LavkaCb(issue_id=ny_id))
    assert "Утка" in (last_screen(h).text or last_screen(h).caption)
    await h.click(CLIENT, CardCb(action="plus", index=0, item_id=duck_item, issue_id=ny_id))
    await h.click(CLIENT, ListCb(action="next", issue_id=ny_id))
    await h.click(CLIENT, CheckoutCb(action="confirm"))
    await h.click(CLIENT, CheckoutCb(action="data_ok"))
    await h.click(CLIENT, CheckoutCb(action="skip"))
    async with h.maker() as s:
        orders = list(await s.scalars(select(Order)))
        assert [o.issue_id for o in orders] == [ny_id]
        # Блюда вне лавки к особой лавке не прикрепляются.
        eva = await customer_service.get_or_create(s, CLIENT, "eva")
        assert await order_service.attachable_orders(s, eva) == []

    # Кнопка под постом недельной ведёт сразу в её меню, без вопроса.
    await h.send(CLIENT, f"/start menu_{week_id}")
    assert "Суп" in (last_screen(h).text or last_screen(h).caption)


async def test_package_05_12_chat_order(harness):
    """
    05.12: заказ сообщением в группе. Знакомый клиент — заказ сразу (👍 и личка),
    новый — кнопка в бота с собранной корзиной, ошибки — «не понял»,
    обычная переписка — тишина, несколько лавок — вопрос «К какой лавке?».
    """
    from aiogram.methods import SetMessageReaction

    from culinary_bot.bot.callbacks import ChatOrderCb
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import customers as customer_service
    from culinary_bot.services import issues as issue_service

    h = harness
    await h.send(OWNER, "/connect", chat_id=GROUP)
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Суп", price_cents=1000)
        pie = await catalog_service.create_dish(s, name="Пирог", price_cents=1400)
        lavka = await issue_service.create_draft(s, "Недельная")
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.add_dish_to_issue(s, lavka, pie)
        await issue_service.open_issue(s, lavka)
        lavka.group_text_message_id = 777  # пост лавки в группе
        eva = await customer_service.get_or_create(s, CLIENT, "eva")
        customer_service.save_contact(eva, name="Ева", phone="+382 67 111 222", delivery_type="pickup", address=None)
        eva.privacy_accepted = True
        await s.commit()
        lavka_id = lavka.id

    # Обычная переписка без ответа на пост — бот молчит.
    calls = len(h.fake.calls)
    await h.send(CLIENT, "приеду в 5-6 вечера", chat_id=GROUP)
    await h.send(CLIENT, "3", chat_id=GROUP)
    assert len(h.fake.calls) == calls

    # Ответом на пост — «не понял», если цифры есть, а пар нет.
    await h.send(CLIENT, "уха 2", chat_id=GROUP, reply_to_id=777)
    assert "Не понял заказ" in h.fake.texts()[-1]
    # Нет такого номера — тоже «не понял».
    await h.send(CLIENT, "7-2", chat_id=GROUP)
    assert "Не понял заказ" in h.fake.texts()[-1]

    # Знакомый клиент, каждая пара с новой строки — заказ сразу.
    await h.send(CLIENT, "1-2\n2-1 пожалуйста", chat_id=GROUP)
    assert any(isinstance(c, SetMessageReaction) for c in h.fake.calls)
    to_client = [c for c in h.fake.calls if getattr(c, "chat_id", None) == CLIENT][-1]
    assert "Суп" in to_client.text and "Пирог" in to_client.text
    async with h.maker() as s:
        order = (await s.scalars(select(Order))).one()
        assert {i.name: i.quantity for i in order.items} == {"Суп": 2, "Пирог": 1}
    # Ответом на пост — остальной текст уходит в комментарий (это добавка к заказу).
    await h.send(CLIENT, "ещё 1-1 без лука", chat_id=GROUP, reply_to_id=777)
    async with h.maker() as s:
        orders = list(await s.scalars(select(Order).order_by(Order.id)))
        assert len(orders) == 2 and orders[1].comment == "без лука"

    # Новый клиент — кнопка в бота, корзина уже собрана.
    await h.send(5, "2-3", chat_id=GROUP)
    reply = last_screen(h)
    assert reply.chat_id == GROUP and reply.reply_markup.inline_keyboard[0][0].url.endswith(f"start=cart_{lavka_id}")
    await h.send(5, f"/start cart_{lavka_id}")
    labels = [b.text for row in last_screen(h).reply_markup.inline_keyboard for b in row]
    assert "3" in labels and any("Оформить заказ" in t for t in labels)

    # Пары и непонятные слова без ответа на пост — бот переспрашивает (06.12).
    async def press_on(msg, user_id, issue_id):
        q = fake_message(GROUP, "?", reply_to=msg)
        cb = CallbackQuery(
            id=str(next(_ids)),
            from_user=User(id=user_id, is_bot=False, first_name="X"),
            chat_instance="ci",
            message=q,
            data=ChatOrderCb(issue_id=issue_id).pack(),
        )
        await h.dp.feed_update(h.bot, Update(update_id=next(_ids), callback_query=cb))

    typo = await h.send(CLIENT, "пожалуйсто 2-1", chat_id=GROUP)
    question = last_screen(h)
    assert question.text == "Похоже на заказ: Пирог ×1 - оформить?"
    await press_on(typo, CLIENT, 0)  # «Нет» — ничего не оформляем
    async with h.maker() as s:
        assert len(list(await s.scalars(select(Order)))) == 2
    await press_on(typo, CLIENT, lavka_id)  # «Да» — добавка к заказу Евы
    async with h.maker() as s:
        assert len(list(await s.scalars(select(Order)))) == 3

    # Две лавки и сообщение не ответом на пост — «К какой лавке заказ?»; нажать может только автор.
    async with h.maker() as s:
        duck = await catalog_service.create_dish(s, name="Утка", price_cents=3000)
        ny = await issue_service.create_draft(s, "Новогодняя")
        await issue_service.add_dish_to_issue(s, ny, duck)
        issue_service.set_special(ny, True)
        await issue_service.open_issue(s, ny)
        await s.commit()
        ny_id = ny.id
    msg = await h.send(CLIENT, "1-1", chat_id=GROUP)
    question = last_screen(h)
    assert "К какой лавке" in question.text
    assert [row[0].text for row in question.reply_markup.inline_keyboard] == ["Недельная", "⭐ Новогодняя"]

    async def press(user_id):
        q = fake_message(GROUP, "К какой лавке заказ?", reply_to=msg)
        cb = CallbackQuery(
            id=str(next(_ids)),
            from_user=User(id=user_id, is_bot=False, first_name="X"),
            chat_instance="ci",
            message=q,
            data=ChatOrderCb(issue_id=ny_id).pack(),
        )
        await h.dp.feed_update(h.bot, Update(update_id=next(_ids), callback_query=cb))

    await press(5)
    assert any("для автора" in (getattr(c, "text", "") or "") for c in h.fake.calls[-2:])
    await press(CLIENT)
    async with h.maker() as s:
        assert [o.issue_id for o in await s.scalars(select(Order).order_by(Order.id))][-1] == ny_id


async def test_repeat_lavka_and_dates(harness):
    """06.12: «🔁 Повторить лавку» — черновик-копия; даты в списке выпусков; кнопка «в архив»."""
    from culinary_bot.services import catalog as catalog_service
    from culinary_bot.services import issues as issue_service

    h = harness
    async with h.maker() as s:
        soup = await catalog_service.create_dish(s, name="Суп", price_cents=1000)
        pie = await catalog_service.create_dish(s, name="Пирог", price_cents=1400)
        lavka = await issue_service.create_draft(s, "GREAT HITS")
        lavka.header = "Шапка"
        await issue_service.add_dish_to_issue(s, lavka, soup)
        await issue_service.add_dish_to_issue(s, lavka, pie)
        lavka.items[1].price_cents = 1500  # цена в лавке отличалась от каталога
        lavka.items[0].is_active = False  # суп тогда закончился
        await issue_service.open_issue(s, lavka)
        await issue_service.close_issue(s, lavka)
        await s.commit()
        lavka_id = lavka.id

    await h.click(OWNER, IssueCb(action="view", issue_id=lavka_id))
    labels = [b.text for row in last_screen(h).reply_markup.inline_keyboard for b in row]
    assert "✅ Развезено - в архив" in labels and "🔁 Повторить лавку" in labels

    await h.click(OWNER, IssueCb(action="repeat", issue_id=lavka_id))
    async with h.maker() as s:
        copy = (await s.scalars(select(Issue).where(Issue.id != lavka_id))).one()
        assert copy.title == "GREAT HITS (повтор)" and copy.status == IssueStatus.DRAFT and copy.header == "Шапка"
        assert [(i.name, i.price_cents, i.is_active) for i in copy.items] == [("Суп", 1000, True), ("Пирог", 1500, True)]

    # В списке выпусков — дата рядом с названием.
    await h.click(OWNER, AdmCb(section="issues"))
    labels = [b.text for row in last_screen(h).reply_markup.inline_keyboard for b in row]
    assert any(t.startswith("🔒 GREAT HITS · ") for t in labels)
