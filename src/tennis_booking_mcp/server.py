"""MCP server for tennis court booking via Tallanto API (T14 club)."""

from __future__ import annotations

import logging
import os
import sys
from datetime import date, datetime, timedelta

from mcp.server.fastmcp import FastMCP

from tennis_booking_mcp.tallanto import TallantoClient, TallantoError

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = FastMCP("tennis-booking")

_client: TallantoClient | None = None


def _get_client() -> TallantoClient:
    global _client
    if _client is None:
        base_url = os.environ.get("TALLANTO_BASE_URL", "")
        username = os.environ.get("TALLANTO_USERNAME", "")
        password = os.environ.get("TALLANTO_PASSWORD", "")
        server_token = os.environ.get("TALLANTO_SERVER_TOKEN", "")
        if not base_url or not username or not password:
            raise TallantoError(
                "Missing TALLANTO_BASE_URL, TALLANTO_USERNAME, "
                "or TALLANTO_PASSWORD environment variables."
            )
        kwargs: dict = {
            "base_url": base_url,
            "username": username,
            "password": password,
        }
        if server_token:
            kwargs["server_token"] = server_token
        _client = TallantoClient(**kwargs)
    return _client


def _format_dt(dt_str: str) -> tuple[str, str]:
    """Parse 'YYYY-MM-DD HH:MM:SS' → (day_display, time_HH:MM)."""
    try:
        dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
        weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        wd = weekdays[dt.weekday()]
        return f"{wd} {dt.strftime('%d.%m.%Y')}", dt.strftime("%H:%M")
    except (ValueError, TypeError):
        return dt_str, ""


def _class_line(cls: dict) -> str:
    """Format one class for display in a list."""
    _, t_start = _format_dt(cls.get("date_start", ""))
    _, t_end = _format_dt(cls.get("date_finish", ""))

    name = cls.get("name", "")
    seats = cls.get("remaining_seats", "?")
    total = cls.get("number_seats", "?")
    cid = cls.get("id", "")

    employees = cls.get("most_class_employees") or {}
    trainer = ", ".join(employees.values()) if employees else ""

    line = f"  {t_start}-{t_end} | {name}"
    if trainer:
        line += f" | {trainer}"
    line += f" | Мест: {seats}/{total}"
    line += f"  [ID: {cid}]"
    return line


# ------------------------------------------------------------------
# Tools
# ------------------------------------------------------------------


@mcp.tool()
async def list_available_slots(date_str: str = "", days: int = 7) -> str:
    """Показать расписание занятий теннисного клуба Т14.

    Возвращает список всех занятий на указанные даты, сгруппированных по дням.
    Каждое занятие содержит: время, название (включает уровень и тренера),
    имя тренера, количество свободных мест и ID для записи.

    Уровни занятий (от названия можно определить уровень):
    - Детские: «Красный мяч» (5-6 лет), «Оранжевый мяч» (7-9), «Зелёный мяч» (10-12), «Жёлтый мяч» (13-15)
    - Взрослые: «Начинающий уровень», «Продолжающий уровень», «Играющий уровень»

    Используй эту информацию чтобы фильтровать занятия по уровню пользователя
    и предлагать только подходящие. Также сверяй с Google Calendar пользователя,
    чтобы не предлагать занятия, конфликтующие с другими событиями.

    Args:
        date_str: Дата начала в формате YYYY-MM-DD (по умолчанию: сегодня).
        days: Количество дней для просмотра, 1-14 (по умолчанию: 7).
    """
    if days < 1 or days > 14:
        return "Ошибка: количество дней должно быть от 1 до 14."

    try:
        start = date.fromisoformat(date_str) if date_str else date.today()
    except ValueError:
        return f"Ошибка: неверный формат даты '{date_str}'. Используйте YYYY-MM-DD."

    end = start + timedelta(days=days - 1)

    try:
        client = _get_client()
        classes = await client.list_classes(start.isoformat(), end.isoformat())
    except TallantoError as e:
        return f"Ошибка: {e}"
    except Exception:
        logger.exception("Failed to list classes")
        return "Ошибка: не удалось подключиться к системе бронирования."

    if not classes:
        return f"Нет занятий с {start.isoformat()} по {end.isoformat()}."

    # Group by date
    by_day: dict[str, list[dict]] = {}
    for cls in classes:
        day = cls.get("date_start", "")[:10]
        by_day.setdefault(day, []).append(cls)

    lines = [f"Расписание Т14 ({start.isoformat()} — {end.isoformat()}):\n"]
    for day_key in sorted(by_day):
        day_label, _ = _format_dt(day_key + " 00:00:00")
        lines.append(f"{day_label}:")
        for cls in sorted(by_day[day_key], key=lambda c: c.get("date_start", "")):
            lines.append(_class_line(cls))
        lines.append("")

    lines.append(f"Всего: {len(classes)} занятий.")
    return "\n".join(lines)


@mcp.tool()
async def book_court(class_id: str, abonement_id: str = "") -> str:
    """Записаться на занятие в теннисном клубе Т14.

    Создаёт запись пользователя на конкретное занятие по его ID.
    ID занятия можно получить из вывода list_available_slots.

    Возможные статусы после записи:
    - «Предварительно записан» — запись подтверждена, место зарезервировано
    - «В очереди» (in-query) — мест нет, пользователь в листе ожидания

    ПРАВИЛО 24 ЧАСОВ: если до занятия менее 24 часов, ОБЯЗАТЕЛЬНО предупреди
    пользователя ПЕРЕД вызовом этого инструмента — отмена на таком сроке будет
    засчитана системой как ПРОГУЛ (списание посещения с абонемента без
    фактического занятия). Пользователь должен явно подтвердить, что понимает это.

    Args:
        class_id: ID занятия (из вывода list_available_slots).
        abonement_id: ID абонемента (необязательно, система выберет подходящий).
    """
    try:
        client = _get_client()
        result = await client.registration_to_class(class_id, abonement_id)
    except TallantoError as e:
        return f"Ошибка: {e}"
    except Exception:
        logger.exception("Failed to book")
        return "Ошибка: не удалось подключиться к системе бронирования."

    name = result.get("name", "")
    day, t_start = _format_dt(result.get("date_start", ""))
    _, t_end = _format_dt(result.get("date_finish", ""))
    status = result.get("most_class_contacts_status", "")
    status_text = result.get("most_class_contacts_status_translated", status)

    if status == "in-query":
        return (
            f"Вы записаны в очередь:\n"
            f"  Занятие: {name}\n"
            f"  Дата: {day}\n"
            f"  Время: {t_start}-{t_end}\n"
            f"  Статус: {status_text}"
        )

    return (
        f"Запись подтверждена:\n"
        f"  Занятие: {name}\n"
        f"  Дата: {day}\n"
        f"  Время: {t_start}-{t_end}\n"
        f"  Статус: {status_text}"
    )


@mcp.tool()
async def cancel_booking(class_id: str) -> str:
    """Отменить запись на занятие в теннисном клубе Т14.

    Снимает пользователя с занятия. После отмены место освобождается.

    ПРАВИЛО 24 ЧАСОВ: отмена менее чем за 24 часа до начала занятия
    засчитывается системой как ПРОГУЛ — посещение списывается с абонемента
    без фактического занятия. Это необратимо. ОБЯЗАТЕЛЬНО предупреди
    пользователя и получи явное подтверждение ПЕРЕД вызовом этого инструмента.

    При отмене более чем за 24 часа — без штрафа, посещение возвращается.

    Args:
        class_id: ID занятия (из вывода get_my_bookings).
    """
    try:
        client = _get_client()
        result = await client.de_registration_to_class(class_id)
    except TallantoError as e:
        return f"Ошибка: {e}"
    except Exception:
        logger.exception("Failed to cancel")
        return "Ошибка: не удалось подключиться к системе бронирования."

    name = result.get("name", "")
    day, t_start = _format_dt(result.get("date_start", ""))
    _, t_end = _format_dt(result.get("date_finish", ""))

    return (
        f"Запись отменена:\n"
        f"  Занятие: {name}\n"
        f"  Дата: {day}\n"
        f"  Время: {t_start}-{t_end}"
    )


@mcp.tool()
async def get_my_bookings() -> str:
    """Показать текущие записи пользователя на занятия в теннисном клубе Т14.

    Возвращает список занятий, на которые пользователь записан, сгруппированных
    по дням. Каждая запись содержит: время, название занятия (включая уровень
    и тренера), статус записи и ID для отмены.

    Также показывает информацию об абонементах пользователя (название, срок
    действия, остаток посещений).

    Используй данные из этого вывода чтобы понять предпочтения пользователя:
    уровень (начинающий/продолжающий/играющий), любимого тренера, привычное
    время занятий. Это поможет предлагать подходящие слоты при бронировании.
    """
    try:
        client = _get_client()
        classes = await client.list_my_classes()
    except TallantoError as e:
        return f"Ошибка: {e}"
    except Exception:
        logger.exception("Failed to get bookings")
        return "Ошибка: не удалось подключиться к системе бронирования."

    if not classes:
        return "У вас нет записей на ближайшие занятия."

    by_day: dict[str, list[dict]] = {}
    for cls in classes:
        day = cls.get("date_start", "")[:10]
        by_day.setdefault(day, []).append(cls)

    lines = ["Ваши записи:\n"]
    i = 1
    for day_key in sorted(by_day):
        day_label, _ = _format_dt(day_key + " 00:00:00")
        lines.append(f"{day_label}:")
        for cls in sorted(by_day[day_key], key=lambda c: c.get("date_start", "")):
            _, t_start = _format_dt(cls.get("date_start", ""))
            _, t_end = _format_dt(cls.get("date_finish", ""))
            name = cls.get("name", "")
            cid = cls.get("id", "")
            status = cls.get("most_class_contacts_status_translated", "")

            line = f"  {i}. {t_start}-{t_end} | {name}"
            if status:
                line += f" | {status}"
            line += f"  [ID: {cid}]"
            lines.append(line)
            i += 1
        lines.append("")

    # Append subscription info
    try:
        abonements = await client.list_abonements()
        if abonements:
            lines.append("Абонементы:")
            for ab in abonements:
                tpl = ab.get("template_name", "")
                finish = ab.get("finish_date", "")
                left = ab.get("num_visit_left", "?")
                vtype = ab.get("num_visit_type_translated", "посещений")
                lines.append(f"  {tpl} — до {finish}, осталось {left} {vtype}")
    except Exception:
        pass

    return "\n".join(lines)