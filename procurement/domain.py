import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")
CLOCK_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
OFFSET_PATTERN = r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"

ACTORS = {
    "anna": ("Анна", "Тендерный специалист"),
    "ilya": ("Илья", "Закупщик"),
    "olga": ("Ольга", "Руководитель"),
}
TASKS = {
    "questions": ("Подготовить и отправить вопросы", "anna"),
    "price": ("Подтвердить закупочную цену", "ilya"),
    "kit": ("Проверить комплект", "olga"),
    "submission": ("Подать заявку", "anna"),
}


class InputError(Exception):
    def __init__(self, message, *, status=422, field=None, code=None):
        super().__init__(message)
        self.status = status
        self.field = field
        self.code = code


def source_moment(value):
    if not isinstance(value, str) or not re.fullmatch(
        CLOCK_PATTERN + r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?" + OFFSET_PATTERN, value
    ):
        raise ValueError("Требуется момент с часовым смещением.")
    return datetime.fromisoformat(value).astimezone(UTC)


def local_moment(value, field="candidate"):
    if not isinstance(value, str) or not re.fullmatch(CLOCK_PATTERN + OFFSET_PATTERN + "?", value):
        raise InputError("Введите дату и время по Лондону.", field=field)
    try:
        submitted = datetime.fromisoformat(value)
        wall = submitted.replace(tzinfo=None)
        possible = {
            instant
            for fold in (0, 1)
            if (instant := wall.replace(tzinfo=LONDON, fold=fold).astimezone(UTC))
            .astimezone(LONDON).replace(tzinfo=None) == wall
        }
    except (ValueError, OverflowError) as error:
        raise InputError("Введите корректную дату и время.", field=field) from error
    if not possible:
        raise InputError("Такого местного времени нет из-за перевода часов.", field=field)
    if submitted.tzinfo is not None:
        instant = submitted.astimezone(UTC)
        if instant not in possible:
            raise InputError("Смещение не соответствует времени в Лондоне.", field=field)
        return instant
    if len(possible) != 1:
        raise InputError("Время повторяется. Укажите смещение +01:00 или +00:00.", field=field, code="ambiguous")
    return possible.pop()


def calendar_day(value, field="valid_through"):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise InputError("Укажите последний день действия цены.", field=field)


def money(value, currency):
    if currency != "GBP":
        raise InputError("Доступна валюта GBP.", field="currency")
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,12}(?:[.,][0-9]{1,2})?", value.strip()):
        raise InputError("Введите цену с двумя дробными знаками или меньше.", field="amount")
    amount = Decimal(value.strip().replace(",", ".")).quantize(Decimal("0.01"))
    if amount <= 0:
        raise InputError("Цена должна быть больше нуля.", field="amount")
    return amount


def london_date(instant):
    return instant.astimezone(LONDON).date()


def shown(instant):
    if instant is None:
        return "—"
    local = instant.astimezone(LONDON)
    offset = local.strftime("%z")
    clock = "%H:%M:%S" if local.second or local.microsecond else "%H:%M"
    return local.strftime(f"%d.%m.%Y, {clock}") + f" UTC{offset[:3]}:{offset[3:]}"


def encoded(instant):
    return instant.astimezone(UTC).isoformat() if instant else None


@dataclass(frozen=True)
class Effect:
    code: str
    allowed: bool
    message: str
    owner: str | None = None
    task: str | None = None


def evaluate(candidate, deadline, valid_through, now, *, disputed=False, closed=False):
    if closed:
        return Effect("closed", False, "Карточка доступна для просмотра.")
    if disputed or deadline is None:
        return Effect("uncertain", False, "Официальный срок подачи требует проверки.")
    if now >= deadline:
        return Effect("expired", False, "Официальный срок подачи истёк.")
    if candidate is None:
        return Effect("unset", False, "План не задан.")
    if candidate >= deadline:
        return Effect("outside", False, "Плановая подача должна быть раньше официального срока.")
    if candidate <= now:
        return Effect("past", False, "Плановая подача должна быть позже текущего времени.")
    if valid_through is None:
        return Effect("initial", True, "Нужно первичное подтверждение цены.", "ilya", "price")
    if london_date(candidate) > valid_through:
        return Effect("review", True, f"Цена действует до {valid_through:%d.%m.%Y} включительно. Илье нужно подтвердить цену на дату подачи.", "ilya", "price")
    return Effect("covered", True, f"Цена действует на дату подачи, до {valid_through:%d.%m.%Y} включительно.")
