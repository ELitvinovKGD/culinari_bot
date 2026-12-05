"""
Заказ сообщением в группе (решение от 05.12, «заказ одной строкой»).

Раньше, до бота, клиенты заказывали в группе одной строкой вида «3-2 5-1»
(блюдо №3 — две порции, №5 — одна), и им так привычнее. Этот модуль
разбирает такое сообщение и переносит его в обычный заказ.

Здесь только разбор текста и работа с корзиной — без Telegram. Что ответить
в группе и кому написать в личку, решает bot/handlers/group.py.

Два режима разбора:
    свободный (ответ на пост лавки) — пары находим где угодно, остальной
        текст уходит в комментарий к заказу: «3-2 5-1 без лука» → комментарий «без лука»;
    строгий (сообщение НЕ ответом на пост) — в группе идёт обычная переписка,
        и бот не должен принимать за заказ «приеду в 5-6». Поэтому сразу
        оформляем, только если кроме пар лишь вежливые слова («пожалуйста», «шт»).
        Есть пары и другие слова (опечатка «пожалуйсто», «без лука») — бот
        переспрашивает «Похоже на заказ… - оформить?» (решение от 06.12).
"""

import re
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot.db.models import Customer, Issue, IssueItem
from culinary_bot.services import ServiceError
from culinary_bot.services import cart as cart_service
from culinary_bot.services import issues as issue_service

# Пара «номер блюда - количество»: 3-2, 3 - 2, 3х2 (русская х), 3x2, 3×2, 3*2, 3–2 (длинное тире).
# (?<!\d) и (?!\d) — «не цифра слева/справа»: чтобы из телефона 067-123-456
# не вырезалась пара «67-12». Двоеточие не берём: «в 12:30» — это время, а не заказ.
PAIR = re.compile(r"(?<![\d.,])(\d{1,2})\s*(?:-|–|—|x|х|×|\*)\s*(\d{1,2})(?![\d.,:])", re.IGNORECASE)

# Слова, которые не мешают строгому режиму: вежливость и «штуки».
POLITE_WORDS = {
    "пожалуйста", "пжл", "пж", "плиз", "плз", "please", "спасибо", "спс",
    "привет", "здравствуйте", "добрый", "доброе", "день", "вечер", "утро",
    "хочу", "можно", "мне", "нам", "и", "а", "ещё", "еще", "бы", "буду", "будем",
    "шт", "штук", "штуки", "штука", "порция", "порции", "порций", "пор",
    "заказ", "заказать", "закажу", "запишите", "запишу", "давайте", "благодарю",
}

# Слова из букв (русских и латинских); всё остальное — знаки препинания и эмодзи.
WORD = re.compile(r"[a-zа-яё]+", re.IGNORECASE)


@dataclass
class Parsed:
    """
    Что удалось понять из сообщения.

    pairs   — [(номер блюда, количество), ...] в порядке написания;
    comment — остаток текста без пар (в свободном режиме уйдёт в комментарий);
    clean   — кроме пар только вежливые слова и знаки (условие строгого режима);
    has_digits — в тексте есть цифры: человек, видимо, пытался заказать.
    """

    pairs: list[tuple[int, int]] = field(default_factory=list)
    comment: str = ""
    clean: bool = False
    has_digits: bool = False


def parse(text: str) -> Parsed:
    """Найти пары «номер - количество» и понять, что осталось кроме них."""
    pairs = [(int(m.group(1)), int(m.group(2))) for m in PAIR.finditer(text)]
    rest = PAIR.sub(" ", text)
    words = [w.lower() for w in WORD.findall(rest)]
    # Цифры, оставшиеся вне пар (одиночное «3»), делают сообщение «нечистым».
    stray_digits = any(ch.isdigit() for ch in rest)
    clean = bool(pairs) and not stray_digits and all(w in POLITE_WORDS for w in words)
    # Комментарий: остаток без вежливых слов, лишних пробелов и висящих запятых.
    tokens = re.sub(r"\s+", " ", rest).strip(" ,.;!-–—\n").split(" ")
    # Вежливые слова в начале («ещё», «привет, мне») в комментарий шефу не нужны.
    while tokens and not any(ch.isdigit() for ch in tokens[0]) and "".join(WORD.findall(tokens[0])).lower() in POLITE_WORDS | {""}:
        tokens.pop(0)
    comment = " ".join(tokens).strip(" ,.;!-–—")
    if all(w in POLITE_WORDS for w in words) and not stray_digits:
        comment = ""
    return Parsed(pairs=pairs, comment=comment[:500], clean=clean, has_digits=any(ch.isdigit() for ch in text))


def is_order(parsed: Parsed, *, strict: bool) -> bool:
    """
    Считать ли сообщение заказом.

    Строго (не ответ на пост): только пары и вежливые слова.
    Свободно (ответ на пост лавки): достаточно хотя бы одной пары.
    """
    return parsed.clean if strict else bool(parsed.pairs)


def match_items(lavka: Issue, pairs: list[tuple[int, int]]) -> dict[int, tuple[IssueItem, int]]:
    """
    Сопоставить номера из сообщения с блюдами лавки.

    Номер — тот же, что в посте лавки (позиция «01», «02»…). Один номер
    дважды («3-1 3-1») — количества складываются.
    Возвращает {id позиции: (позиция, количество)}.
    ServiceError — нет такого номера, блюдо снято с продажи или количество 0.
    """
    by_number = {item.position: item for item in issue_service.active_items(lavka)}
    result: dict[int, tuple[IssueItem, int]] = {}
    for number, qty in pairs:
        item = by_number.get(number)
        if item is None or qty <= 0:
            raise ServiceError(f"Не понял номер {number}")
        old = result.get(item.id, (item, 0))[1]
        result[item.id] = (item, min(old + qty, cart_service.MAX_QUANTITY))
    return result


async def fill_cart(session: AsyncSession, customer: Customer, lavka: Issue, items: dict[int, tuple[IssueItem, int]]) -> None:
    """
    Положить в корзину клиента ровно то, что он написал (прежнее по этой лавке — убрать).

    Корзину используем, чтобы не дублировать оформление: place_order берёт
    заказ из корзины, а новый клиент по кнопке из группы попадает в бота
    уже с собранной корзиной и только дооформляет данные.
    """
    for cart_item in await cart_service.get_cart(session, customer, lavka):
        await session.delete(cart_item)
    await session.flush()
    for item, qty in items.values():
        await cart_service.change_quantity(session, customer, item, qty)


def is_known(customer: Customer) -> bool:
    """
    «Знакомый» клиент: уже видел уведомление о данных и всё заполнил —
    заказ можно оформить сразу, ничего не спрашивая.
    """
    return customer.privacy_accepted and customer.has_saved_data()
