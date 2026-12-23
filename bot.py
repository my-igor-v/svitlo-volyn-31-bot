
import requests
import os
import json
from html import escape
from urllib.parse import urlencode
from time import perf_counter
from math import ceil

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

DEFAULT_GROUP = "3.1"
SUPPORTED_GROUPS = (DEFAULT_GROUP, "5.1")
GROUP_CHANNEL_URLS = {
    "3.1": "https://t.me/svitlo_volyn_3_1",
    "5.1": "https://t.me/svitlo_volyn_5_1",
}
API_URL = "https://api.lapka.help/v1/regions/lutsk"
LAPKA_OPERATOR_KEY = "volynska_oblast_oblenergo"
LAPKA_SNAPSHOT_MAX_AGE_SECONDS = 5 * 60
OFFICIAL_SCHEDULE_URL = (
    "https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/"
    "hrafik-vidkliuchen/pagephp.php#move&gsc.tab=0"
)
CHANNEL = -1005797244247
STATE_FILE = Path("state.json")
KYIV = ZoneInfo("Europe/Kyiv")
REMINDER_MINUTES = 15
RECENT_PUBLICATION_MINUTES = 30
MORNING_REPOST_HOUR = 7
MORNING_REPOST_END_HOUR = 8
# Окремі інтервали службових сповіщень (не свіжості даних).
MONITOR_ALERT_SECONDS = 15 * 60
LAPKA_ALERT_SECONDS = 10 * 60
LAPKA_REPEAT_SECONDS = 3 * 60 * 60
LAPKA_RECOVERY_RETRY_SECONDS = 60 * 60

MONTHS = [
    "січня", "лютого", "березня",
    "квітня", "травня", "червня",
    "липня", "серпня", "вересня",
    "жовтня", "листопада", "грудня"
]

WEEKDAYS = [
    "понеділок", "вівторок", "середа",
    "четвер", "п’ятниця", "субота", "неділя"
]


def group_state_file(group):
    if group not in SUPPORTED_GROUPS:
        raise ValueError("Невідома група")
    return STATE_FILE if group == DEFAULT_GROUP else Path("state_5_1.json")


def load_state(path=None):
    path = STATE_FILE if path is None else path
    if path.exists():
        return json.loads(
            path.read_text(encoding="utf-8")
        )

    return {}


def save_state(state, path=None):
    path = STATE_FILE if path is None else path
    temp = path.with_suffix(".tmp")

    temp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    temp.replace(path)


def fetch_lapka_region(api_key):
    """Один запит до регіонального API для всіх черг."""
    if not api_key or not api_key.strip():
        raise RuntimeError("Не задано LAPKA_API_KEY")
    headers = {
        "X-API-Key": api_key,
        "Accept": "application/json"
    }

    print("Отримання даних API: 1/1 | Волинська область (усі черги)")
    print("Час початку запиту:", datetime.now(KYIV).isoformat())

    try:
        response = requests.get(
            API_URL,
            headers=headers,
            timeout=20,
            allow_redirects=False
        )

        print("API HTTP:", response.status_code)
        print("\n=== Діагностика API ===")
        print("Час отримання:", datetime.now(KYIV).isoformat())
        print("Тривалість HTTP-запиту:", response.elapsed.total_seconds(), "сек")

        for header in (
            "Date",
            "Age",
            "Cache-Control",
            "ETag",
            "Last-Modified",
            "CF-Cache-Status",
            "X-Cache",
            "Via",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
            "X-RateLimit-Rpm-Remaining"
        ):
            print(f"{header}: {response.headers.get(header, 'відсутній')}")

        print("=======================\n")

        if response.status_code in (401, 403):
            raise RuntimeError("Помилка авторизації API")

        if response.status_code == 429:
            raise RuntimeError("Перевищено ліміт запитів API")

        if response.status_code != 200:
            raise RuntimeError(
                f"Помилка API: HTTP {response.status_code}"
            )

        data = response.json()

        if not isinstance(data, dict):
            raise ValueError("Некоректна відповідь API")

        return data

    except (requests.RequestException, ValueError) as error:
        raise RuntimeError(
            f"Помилка отримання API: {type(error).__name__}"
        ) from None



def extract_lapka_queue(data, group):
    """Перетворення регіональної відповіді на попередній формат бота."""
    if group not in SUPPORTED_GROUPS:
        raise ValueError("Невідома група")
    if not isinstance(data, dict):
        raise ValueError("Некоректна регіональна відповідь Лапки")
    if data.get("appSlug") != "lutsk" or data.get("areaSlug") != "volynska-oblast":
        raise ValueError("Некоректний регіон Лапки")
    operators = data.get("operators")
    if not isinstance(operators, list):
        raise ValueError("Лапка: відсутній список операторів")
    matches = [
        item for item in operators
        if isinstance(item, dict) and item.get("key") == LAPKA_OPERATOR_KEY
    ]
    if len(matches) != 1:
        raise ValueError("Лапка: оператор Волиньобленерго відсутній або дублюється")
    operator = matches[0]
    if (operator.get("type") != "oblenergo"
            or operator.get("code") != "oblenergo"
            or data.get("defaultOperatorKey") != LAPKA_OPERATOR_KEY):
        raise ValueError("Лапка: некоректний оператор Волиньобленерго")
    queues = operator.get("queues")
    if not isinstance(queues, list):
        raise ValueError("Лапка: відсутній список черг Волиньобленерго")
    matches = [
        item for item in queues
        if isinstance(item, dict) and item.get("id") == group
    ]
    if len(matches) != 1:
        raise ValueError(f"Лапка: група {group} відсутня або дублюється у Волиньобленерго")
    # Далі працюють усі попередні перевірки дати, групи, джерел
    # та аварійного статусу. Дату і час оновлення не вигадуємо.
    return {
        "region": {
            "slug": data.get("appSlug"),
            "todayDateIso": data.get("todayDateIso"),
            "updatedAt": data.get("updatedAt"),
        },
        "operator": {
            "key": operator.get("key"),
            "hasEmergency": operator.get("hasEmergency"),
            "updatedAt": operator.get("updatedAt"),
        },
        "queue": matches[0],
    }


def save_lapka_snapshot(api_key, path):
    """Підготовка одного знімка для двох незалежних процесів runner."""
    path = Path(path)
    # Не використовуємо попередній знімок, навіть якщо цей запит не вдався.
    path.unlink(missing_ok=True)
    try:
        data = fetch_lapka_region(api_key)
        snapshot = {"schema_version": 1, "data": data}
    except (RuntimeError, ValueError, TypeError) as error:
        # fetch_lapka_region формує безпечні повідомлення без токена.
        print("Лапка недоступна:", str(error))
        snapshot = {"schema_version": 1, "error": str(error)}
    snapshot["fetched_at"] = datetime.now(KYIV).isoformat()
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(snapshot, ensure_ascii=False),
        encoding="utf-8"
    )
    temporary.replace(path)
    print("Спільний знімок Лапки підготовлено; статус:",
          "помилка API" if "error" in snapshot else "отримано")


def read_lapka_snapshot(path):
    try:
        snapshot = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
            raise ValueError("schema")
        fetched_at = datetime.fromisoformat(snapshot["fetched_at"])
        if fetched_at.tzinfo is None:
            raise ValueError("timezone")
        age = (datetime.now(KYIV) - fetched_at).total_seconds()
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        raise RuntimeError("Спільний знімок Лапки відсутній або пошкоджений") from None
    if not 0 <= age <= LAPKA_SNAPSHOT_MAX_AGE_SECONDS:
        raise RuntimeError("Спільний знімок Лапки застарів або має некоректний час")
    print(f"Лапка | Спільний знімок; вік {round(age)} сек; додаткових API-запитів: 0")
    if "error" in snapshot:
        # Не повторюємо невдалий запит для кожної черги.
        error = snapshot["error"]
        if not isinstance(error, str) or not error:
            raise RuntimeError("Некоректний статус спільного знімка Лапки")
        raise RuntimeError(error)
    if not isinstance(snapshot.get("data"), dict):
        raise RuntimeError("Спільний знімок Лапки не містить даних")
    return snapshot["data"]


def get_data(api_key, group=DEFAULT_GROUP):
    if group not in SUPPORTED_GROUPS:
        raise ValueError("Невідома група")
    snapshot_path = os.environ.get("LAPKA_SNAPSHOT_FILE")
    if snapshot_path is not None:
        # У GitHub Actions навіть відсутній/пошкоджений знімок НЕ є
        # підставою для додаткового запиту або переходу на старий API.
        if not snapshot_path:
            raise RuntimeError("Не задано шлях до спільного знімка Лапки")
        data = read_lapka_snapshot(snapshot_path)
    else:
        # Самостійний локальний запуск отримує регіональні дані один раз.
        data = fetch_lapka_region(api_key)
    return extract_lapka_queue(data, group)


def validate_lapka_data(data, now, group=DEFAULT_GROUP):
    if not isinstance(data, dict):
        raise ValueError("Некоректна відповідь API")
    region, operator, queue = (data.get(k) for k in ("region", "operator", "queue"))
    if not all(isinstance(x, dict) for x in (region, operator, queue)):
        raise ValueError("Некоректна структура Лапки")

    checks = (
        ("Дата", region.get("todayDateIso"), now.date().isoformat()),
        ("Регіон", region.get("slug"), "lutsk"),
        ("Група", queue.get("id"), group),
    )
    mismatches = []
    for label, actual, expected in checks:
        # Не друкуємо весь JSON або заголовки авторизації. Обмежуємо
        # значення полів і екрануємо службові символи для журналу.
        shown = repr(actual[:80]) if isinstance(actual, str) else (
            repr(actual)[:80] if type(actual) in (int, float, bool, type(None))
            else f"<{type(actual).__name__}>"
        )
        print(f"Лапка | {label}: {shown}; очікується: {expected}")
        if actual != expected:
            mismatches.append(label.lower())
    if mismatches:
        raise ValueError("Некоректні поля Лапки: " + ", ".join(mismatches))
    return region, operator, queue


def convert_slots(raw_slots):
    if not isinstance(raw_slots, list):
        return None

    if len(raw_slots) == 24:
        mapping = {
            "on": [0, 0],
            "off": [1, 1],
            "first-half-off": [1, 0],
            "second-half-off": [0, 1]
        }

        slots = []

        for slot in raw_slots:
            if not isinstance(slot, str) or slot not in mapping:
                print("Невідомий статус:", slot)
                return None

            slots.extend(mapping[slot])

        return slots

    if len(raw_slots) == 48:
        if any(slot not in ("on", "off") for slot in raw_slots):
            return None

        return [
            1 if slot == "off" else 0
            for slot in raw_slots
        ]

    return None


def format_time(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def get_current_slot(date, now):
    if date == now.date():
        return (now.hour * 60 + now.minute) // 30

    return 0


def has_remaining_outages(date, slots, now):
    """Decide whether the schedule still contains active or future outages."""
    if date < now.date():
        return False
    return any(slots[get_current_slot(date, now):])


def format_duration(minutes):
    hours, minutes = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} год")
    if minutes:
        parts.append(f"{minutes} хв")
    return " ".join(parts) or "0 хв"


def valid_schedule_slots(slots):
    return (
        isinstance(slots, list) and len(slots) == 48
        and all(slot in (0, 1) for slot in slots)
    )


def intervals_overlap(first, second):
    return max(first[0], second[0]) < min(first[1], second[1])


def schedule_changes(previous_slots, slots, current_minutes):
    """Describe unambiguous changes against the last published daily schedule.

    current_minutes is relative to the schedule's date (negative for tomorrow).
    Overlapping one-to-one intervals may be compared; split/merge cases must
    not be misclassified as moves. A disjoint removal/addition is reported
    explicitly without asserting that the two intervals are related.
    """
    notes = {}
    notices = []
    if not valid_schedule_slots(previous_slots) or not valid_schedule_slots(slots):
        return notes, notices

    previous = outage_intervals(previous_slots)
    current = outage_intervals(slots)
    old_to_new = {
        old: [new for new in current if intervals_overlap(old, new)]
        for old in previous
    }
    new_to_old = {
        new: [old for old in previous if intervals_overlap(old, new)]
        for new in current
    }

    for old in previous:
        start, end = old
        if end <= current_minutes or old_to_new[old]:
            continue
        # If the removed interval was already underway, clarify that only the
        # schedule changed, not necessarily the physical supply status.
        note = "скасовано" if start > current_minutes else "скасовано за графіком"
        notices.append((start, f"🟢 {format_time(start)}–{format_time(end)} ({note})"))

    for new in current:
        start, end = new
        matches = new_to_old[new]
        if not matches:
            if end > current_minutes:
                notes[new] = "додано"
            continue
        if len(matches) != 1 or len(old_to_new[matches[0]]) != 1:
            continue  # Split/merge or otherwise ambiguous correspondence.
        old_start, old_end = matches[0]
        if old_start == start or old_end == end:
            difference = (end - start) - (old_end - old_start)
            if difference > 0:
                note = "продовжено"
            elif difference < 0:
                note = "скорочено"
            else:
                continue

            if end > current_minutes:
                notes[new] = note
            elif difference < 0 and old_end > current_minutes:
                # A shortening has moved the scheduled end into the past.
                notices.append((
                    start,
                    f"🟢 {format_time(start)}–{format_time(end)} "
                    f"({note}; за графіком завершено)"
                ))
        elif end > current_minutes and end - start == old_end - old_start:
            notes[new] = "перенесено"

    return notes, [message for _, message in sorted(notices)]


def previous_published_slots(history, date_key):
    # Prefer the last confirmed publication, not an update of past slots that
    # was intentionally not sent. Older state files may only contain slots.
    publication = history.get("_schedule_publications", {}).get(date_key)
    if isinstance(publication, dict) and "slots" in publication:
        return publication["slots"]
    return history.get(date_key)


def create_message(date, slots, updated, changed, now=None, previous_slots=None):
    if now is None:
        now = datetime.now(KYIV)

    title = "Оновлений графік" if changed else "Графік"
    lines = [f"📅 {title} на {date:%d.%m.%y}", ""]
    current_minutes = now.hour * 60 + now.minute
    day_offset = (date - now.date()).days * 1440
    notes, notices = (
        schedule_changes(previous_slots, slots, current_minutes - day_offset)
        if changed else ({}, [])
    )
    intervals = []
    countdown = None
    start = 0

    for i in range(1, len(slots) + 1):
        if i == len(slots) or slots[i] != slots[start]:
            if slots[start]:
                start_minutes, end_minutes = start * 30, i * 30
                until_start = day_offset + start_minutes - current_minutes
                until_end = day_offset + end_minutes - current_minutes
                if until_end > 0:
                    interval = f"🔴 {format_time(start_minutes)}–{format_time(end_minutes)}"
                    note = notes.get((start_minutes, end_minutes))
                    if until_start <= 0:
                        note = note or "триває за графіком"
                        if countdown is None:
                            countdown = f"⏱ До увімкнення за графіком: {format_duration(until_end)}"
                    elif countdown is None:
                        countdown = f"⏱ До відключення: {format_duration(until_start)}"
                    if note:
                        interval += f" ({note})"
                    intervals.append(interval)
            start = i

    lines.extend(notices)
    if intervals:
        lines.extend(intervals)
    elif date == now.date() and any(slots):
        lines.append("🟢 До кінця доби відключення не заплановані.")
    else:
        lines.append("🟢 Погодинні відключення не заплановані.")

    lines.append("")
    if countdown:
        lines.append(countdown)
    if intervals:
        total = f"{sum(slots) / 2:g}".replace(".", ",")
        lines.append(f"⏳ Без світла за добу: {total} год")
    # Час оновлення потрібен для внутрішньої перевірки, але не для підпису.
    return "\n".join(lines).rstrip()


def create_schedule_image(slots, info=()):
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont

    if len(slots) != 48 or any(v not in (0, 1) for v in slots):
        raise RuntimeError("Некоректні інтервали для зображення")

    image = Image.new("RGB", (1200, 400), "#172532")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=28)
    colors = ("#008c55", "#ef4148")
    for hour in range(24):
        x = 100 + round(hour * 1000 / 24)
        cell = Image.new("RGB", (36, 69), colors[slots[2 * hour]])
        ImageDraw.Draw(cell).rectangle((18, 0, 35, 68), fill=colors[slots[2 * hour + 1]])
        mask = Image.new("L", cell.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, 35, 68), radius=8, fill=255)
        image.paste(cell, (x, 62), mask)
        draw.text((x + 18, 151), f"{hour:02d}", font=font, fill="#93acc3", anchor="mm")
    # Shorten only the image label; keep the schedule qualification
    # in the plain-text fallback if sending an image fails.
    info = [
        (kind, "До увімкнення: " if kind == "restore" else label, value)
        for kind, label, value in info
    ]
    for size in range(46, 30, -1):
        try:
            regular = ImageFont.truetype("DejaVuSans.ttf", size)
        except OSError:
            regular = ImageFont.truetype("arial.ttf", size)

        if all(
            158 + regular.getlength(label)
            + regular.getlength(value) <= 1088
            for _, label, value in info
        ):
            break
    for index, (kind, label, value) in enumerate(info):
        y = 220 + index * 62
        x = 106
        color = "#65d6a0" if kind == "restore" else "#f35b62"
        if kind == "total":
            draw.line([(x+22,y-20),(x+4,y+3),(x+17,y+3),(x+12,y+20),(x+36,y-5),(x+23,y-5),(x+22,y-20)], fill=color, width=3, joint="curve")
            draw.line((x+2,y-20,x+38,y+20), fill="#172532", width=8)
            draw.line((x+2,y-20,x+38,y+20), fill=color, width=3)
        else:
            draw.ellipse((x+3,y-16,x+35,y+16), outline=color, width=4)
            draw.line((x+19,y-16,x+19,y-24), fill=color, width=4)
            draw.line((x+12,y-24,x+26,y-24), fill=color, width=4)
            draw.line((x+19,y-9,x+19,y+1,x+26,y+5), fill=color, width=3)
        tx = 158
        draw.text((tx,y), label, font=regular, fill="#93acc3", anchor="lm")
        tx += draw.textlength(label, font=regular)
        draw.text((tx,y), value, font=regular, fill="#ffffff", anchor="lm")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()



def create_dual_schedule_image(slots, info, preview):
    """One PNG, two dated 24-hour scales. Keep the existing hourly renderer."""
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont

    tomorrow_slots = preview.get("slots")
    if not valid_schedule_slots(slots) or not valid_schedule_slots(tomorrow_slots):
        raise RuntimeError("Некоректні інтервали подвійного графіка")
    tomorrow_date = datetime.fromisoformat(preview["date"]).date()
    today_date = tomorrow_date - timedelta(days=1)

    def total_row(day_slots):
        value = f"{sum(day_slots) / 2:g}".replace(".", ",") + " год"
        return ("total", "Без світла за добу: ", value)

    today_info = list(info)
    if not any(kind == "total" for kind, _, _ in today_info):
        today_info.append(total_row(slots))
    day_rows = (
        (today_date, slots, today_info),
        (tomorrow_date, tomorrow_slots, [total_row(tomorrow_slots)]),
    )
    cropped = []
    for day, day_slots, day_info in day_rows:
        with Image.open(BytesIO(create_schedule_image(day_slots, day_info))) as rendered:
            # Remove the unused outer vertical space while keeping the
            # precisely aligned 24-hour cells and all information rows.
            bottom = 220 + (len(day_info) - 1) * 62 + 33
            cropped.append((day, rendered.crop((0, 42, 1200, bottom))))

    header_height = 64
    top_margin, bottom_margin = 20, 26
    section_gap = 30
    height = top_margin + sum(header_height + part.height for _, part in cropped) + section_gap + bottom_margin
    canvas = Image.new("RGB", (1200, height), "#172532")
    draw = ImageDraw.Draw(canvas)
    try:
        date_font = ImageFont.truetype("DejaVuSans.ttf", 38)
    except OSError:
        date_font = ImageFont.truetype("arial.ttf", 38)
    y = top_margin
    for index, (day, part) in enumerate(cropped):
        if index:
            draw.line((100, y + section_gap // 2, 1094, y + section_gap // 2), fill="#405365", width=2)
            y += section_gap
        draw.text((100, y + 6), f"{day:%d.%m.%y}", font=date_font, fill="#e1e7ed", anchor="lt")
        y += header_height
        canvas.paste(part, (0, y))
        y += part.height
    output = BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue()


def join_schedule_caption(lines):
    # Після перенесення таймерів на зображення не залишаємо подвійних
    # порожніх рядків між сьогоднішнім графіком та блоком на завтра.
    result = []
    for line in lines:
        if not line.strip():
            if not result or not result[-1].strip():
                continue
        result.append(line)
    return "\n".join(result).strip()


def format_telegram_schedule(message, source):
    # Форматуємо лише публікації графіків, не нагадування/службові повідомлення.
    lines = []
    has_tomorrow = False
    after_tomorrow_heading = False
    for line in message.splitlines():
        if after_tomorrow_heading and not line.strip():
            continue
        after_tomorrow_heading = False
        text = escape(line)
        if line.startswith(("📅 Графік на ", "📅 Оновлений графік на ", "📅 Завтра, ")):
            icon, title = line.split(" ", 1)
            text = f"{escape(icon)} <b>{escape(title)}</b>"
            if line.startswith("📅 Завтра, "):
                has_tomorrow = True
                after_tomorrow_heading = True
        lines.append(text)
    # Джерело тимчасово приховане за побажанням користувача.
    # official_link = f'<a href="{escape(OFFICIAL_SCHEDULE_URL, quote=True)}">Волиньобленерго</a>'
    # if source == "official":
    #     lines.extend(("", f"Джерело: {official_link}"))
    # elif source == "lapka":
    #     lines.extend(("", "Джерело: Лапка Світла"))
    #     # Попередній перегляд на завтра додається лише з офіційного джерела.
    #     if has_tomorrow:
    #         lines.append(f"Джерело на завтра: {official_link}")
    return "\n".join(lines)


def telegram_share_markup(group):
    query = urlencode({
        "url": GROUP_CHANNEL_URLS[group],
        "text": f"Графіки відключень світла на Волині — група {group}.",
    })
    return {"inline_keyboard": [[{
        "text": "🤝 Запросити сусідів",
        "url": "https://t.me/share/url?" + query,
    }]]}


def send_telegram_photo(message, token, chat_id, slots, *, source=None, dual_preview=None, reply_markup=None):
    fallback_kwargs = {"reply_markup": reply_markup} if reply_markup is not None else {}
    started = perf_counter()
    try:
        info = []
        caption_lines = []
        for line in message.splitlines():
            if line.startswith(("⏱", "⏳")):
                label, value = line[1:].lstrip("\ufe0f ").split(": ", 1)
                kind = "total" if line.startswith("⏳") else ("restore" if "увімкнення" in label else "off")
                info.append((kind, label + ": ", value))
            else:
                caption_lines.append(line)
        photo = (
            create_dual_schedule_image(slots, info, dual_preview)
            if dual_preview is not None else create_schedule_image(slots, info)
        )
        caption = join_schedule_caption(caption_lines)
        if source is not None:
            caption = format_telegram_schedule(caption, source)
    except Exception as error:
        print(f"Генерація PNG: {type(error).__name__}; резервний текст")
        send_telegram(message, token, chat_id, source=source, **fallback_kwargs)
        return False
    print(f"Генерація PNG: {perf_counter()-started:.3f} с; {len(photo)} байт")
    started = perf_counter()
    data = {"chat_id": chat_id, "caption": caption, "show_caption_above_media": "true"}
    if reply_markup is not None:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    if source is not None:
        data["parse_mode"] = "HTML"
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data=data,
            files={"photo": ("schedule.png", photo, "image/png")},
            timeout=30
        )
        result = response.json()
    except (requests.RequestException, ValueError) as error:
        print(f"Фото: результат невідомий ({type(error).__name__}); резервний текст, можливий дубль")
        send_telegram(message, token, chat_id, source=source, **fallback_kwargs)
        return False
    finally:
        print(f"Запит sendPhoto: {perf_counter()-started:.3f} с")
    if response.ok and isinstance(result, dict) and result.get("ok") is True:
        return True  # API confirmed the image, not the text fallback.
    print(f"Фото не підтверджено: HTTP {response.status_code}; резервний текст")
    send_telegram(message, token, chat_id, source=source, **fallback_kwargs)
    return False


def send_telegram(message, token, chat_id=CHANNEL, *, source=None, reply_markup=None, parse_mode=None):
    payload = {"chat_id": chat_id, "text": message}
    if parse_mode is not None:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if source is not None:
        payload.update(
            text=format_telegram_schedule(message, source),
            parse_mode="HTML",
            link_preview_options={"is_disabled": True}
        )
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=30
        )

        if not response.ok:
            raise RuntimeError(
                f"Помилка Telegram: HTTP {response.status_code}"
            )

        if not response.json().get("ok"):
            raise RuntimeError("Telegram не підтвердив надсилання")

    except requests.RequestException:
        raise RuntimeError(
            "Помилка з'єднання з Telegram"
        ) from None


def send_viber(message, token, sender_id):
    try:
        response = requests.post(
            "https://chatapi.viber.com/pa/post",
            headers={"X-Viber-Auth-Token": token},
            json={"auth_token": token, "from": sender_id,
                  "type": "text", "text": message},
            timeout=30
        )
        if not response.ok:
            raise RuntimeError(f"Помилка Viber: HTTP {response.status_code}")
        if response.json().get("status") != 0:
            raise RuntimeError("Viber не підтвердив публікацію")
    except (requests.RequestException, ValueError):
        raise RuntimeError("Помилка запиту Viber") from None


def send_viber_photo(message, token, sender_id, slots, images_token, *, test=False, dual_preview=None):
    if not images_token:
        print("Viber: IMAGES_REPO_TOKEN відсутній; резервний текст")
        send_viber(message, token, sender_id)
        return False

    from io import BytesIO
    from uuid import uuid4
    from base64 import b64encode
    from time import sleep
    started = perf_counter()
    try:
        from PIL import Image
        info, caption_lines = [], []
        for line in message.splitlines():
            if line.startswith(("⏱", "⏳")):
                label, value = line[1:].lstrip("\ufe0f ").split(": ", 1)
                kind = "total" if line.startswith("⏳") else ("restore" if "увімкнення" in label else "off")
                info.append((kind, label + ": ", value))
            else:
                caption_lines.append(line)
        image_bytes = (
            create_dual_schedule_image(slots, info, dual_preview)
            if dual_preview is not None else create_schedule_image(slots, info)
        )
        with Image.open(BytesIO(image_bytes)) as original:
            content = original.crop((100, 0, 1100, original.height)).resize(
                (1130, round(original.height * 1130 / 1000)), Image.Resampling.LANCZOS
            )
            canvas = Image.new("RGB", (1200, content.height + 98), "#172532")
            canvas.paste(content, (35, 49))
            output = BytesIO()
            canvas.save(output, format="JPEG", quality=95)
        photo = output.getvalue()
        caption = join_schedule_caption(caption_lines)
        if len(photo) > 1000000 or len(caption) > 768:
            raise ValueError("Перевищено ліміт Viber")
        print(f"Viber JPEG: {perf_counter()-started:.3f} с; {len(photo)} байт")
        started = perf_counter()
        prefix = "test" if test else "schedule"
        filename = f"{prefix}-{datetime.now(KYIV):%Y%m%d-%H%M%S}-{uuid4().hex}.jpg"
        repo = "my-igor-v/svitlo-volyn-31-images"
        response = requests.put(
            f"https://api.github.com/repos/{repo}/contents/{filename}",
            headers={"Authorization": f"Bearer {images_token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            json={"message": "Upload test Viber schedule" if test else "Upload Viber schedule", "content": b64encode(photo).decode("ascii"), "branch": "main"},
            timeout=20, allow_redirects=False)
        if response.status_code != 201:
            raise RuntimeError(f"GitHub HTTP {response.status_code}")
        print(f"GitHub upload: {perf_counter()-started:.3f} с")
        media = f"https://raw.githubusercontent.com/{repo}/main/{filename}"
        started = perf_counter()
        for delay in (0, 1, 3):
            sleep(delay)
            try:
                check = requests.get(media, timeout=8, allow_redirects=False)
                if check.status_code == 200 and check.content == photo:
                    break
            except requests.RequestException:
                pass
        else:
            raise RuntimeError("Зображення ще недоступне")
        print(f"GitHub raw: {perf_counter()-started:.3f} с")
    except Exception as error:
        print(f"Viber підготовка фото: {type(error).__name__}; резервний текст")
        send_viber(message, token, sender_id)
        return False
    started = perf_counter()
    try:
        response = requests.post("https://chatapi.viber.com/pa/post",
            headers={"X-Viber-Auth-Token": token},
            json={"auth_token": token, "from": sender_id, "type": "picture", "text": caption, "media": media},
            timeout=30, allow_redirects=False)
        result = response.json()
        if response.ok and isinstance(result, dict) and result.get("status") == 0:
            return True  # API confirmed the image, not the text fallback.
        print(f"Viber фото не підтверджено: HTTP {response.status_code}; резервний текст, можливий дубль")
    except (requests.RequestException, ValueError) as error:
        print(f"Viber фото: {type(error).__name__}; резервний текст, можливий дубль")
    finally:
        print(f"Viber picture: {perf_counter()-started:.3f} с")
    send_viber(message, token, sender_id)
    return False


def publish(message, sender, *, on_result=None):
    print(message)
    if sender is None:
        print("Тестовий режим. Повідомлення не надіслано.")
        return False
    result = sender(message)
    if on_result is not None:
        on_result(result)
    print("Повідомлення надіслано")
    return True


def outage_intervals(slots):
    """Return the (start, end) of each outage in minutes from midnight."""
    if not valid_schedule_slots(slots):
        return []
    intervals = []
    start = None
    for index, slot in enumerate(slots + [0]):
        if slot and start is None:
            start = index
        elif not slot and start is not None:
            intervals.append((start * 30, index * 30))
            start = None
    return intervals


def create_reminder(minutes, start, end):
    return (
        f"🔔 {minutes} хв до відключення\n"
        f"🔴 {format_time(start)}–{format_time(end)}"
    )


def create_restore_reminder(minutes, end, *, telegram_html=False):
    time = format_time(end)
    if telegram_html:
        time = f"<b>{time}</b>"
    return (
        f"✅ {minutes} хв до увімкнення\n"
        f"🕒 За графіком: {time}"
    )


def prune_reminder_history(history, now):
    # Keep current/future dates and yesterday; leave existing schedule history untouched.
    cutoff = (now.date() - timedelta(days=1)).isoformat()
    for field in ("_schedule_publications", "_reminders", "_restore_reminders"):
        entries = history.get(field, {})
        for key in list(entries):
            if key[:10] < cutoff:
                del entries[key]


def remember_schedule_publication(history, date_key, slots, now, *, dual_preview=None):
    # Called only after a production channel has acknowledged the full schedule.
    publication = {"sent_at": now.isoformat(), "slots": list(slots)}
    if dual_preview is not None:
        # Only supplied after successful API acknowledgement of the dual image.
        publication["dual_preview"] = {
            "date": dual_preview["date"], "slots": list(dual_preview["slots"])
        }
    history.setdefault("_schedule_publications", {})[date_key] = publication
    prune_reminder_history(history, now)


def publication_for_date(history, date_key):
    publications = history.get("_schedule_publications", {})
    if not isinstance(publications, dict):
        return None
    publication = publications.get(date_key)
    return publication if isinstance(publication, dict) else None


def publication_time(history, date_key):
    publication = publication_for_date(history, date_key)
    if publication is None:
        return None
    try:
        sent = datetime.fromisoformat(publication["sent_at"])
        if sent.tzinfo is None:
            return None
        return sent.astimezone(KYIV)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def morning_repost_due(history, date, now, slots=None):
    """One conditional publication per channel, on the first eligible 07:00–08:00 run."""
    if date != now.date() or not MORNING_REPOST_HOUR <= now.hour < MORNING_REPOST_END_HOUR:
        return False
    yesterday = date - timedelta(days=1)
    original = publication_time(history, date.isoformat())
    later = publication_time(history, yesterday.isoformat())
    # A full publication for today must actually have been sent yesterday,
    # followed by another full schedule for yesterday. Reminders and emergency
    # alerts never write to _schedule_publications.
    if not (
        original is not None
        and later is not None
        and original.date() == yesterday
        and later.date() == yesterday
        and original < later <= now
    ):
        return False
    # Yesterday's last full post may already include today's verified
    # full visual scale. Suppress the recap only when that specific photo
    # was acknowledged, not merely a text preview or a failed photo upload.
    publication = publication_for_date(history, yesterday.isoformat()) or {}
    preview = publication.get("dual_preview")
    original_publication = publication_for_date(history, date.isoformat()) or {}
    if (
        isinstance(preview, dict)
        and preview.get("date") == date.isoformat()
        and valid_schedule_slots(preview.get("slots"))
        and preview["slots"] == original_publication.get("slots")
        and (slots is None or preview["slots"] == slots)
    ):
        print("Ранковий повтор не потрібен: учора вже підтверджено подвійний графік")
        return False
    return True


def published_tomorrow_preview(date, now, history, tomorrow):
    """Return tomorrow's currently verified, already published schedule."""
    if date != now.date() or not isinstance(tomorrow, dict):
        return None
    next_date = now.date() + timedelta(days=1)
    slots = tomorrow.get("slots")
    if (
        tomorrow.get("source") != "official"
        or tomorrow.get("date") != next_date.isoformat()
        or not valid_schedule_slots(slots)
    ):
        return None
    publication = publication_for_date(history, next_date.isoformat())
    sent_at = publication_time(history, next_date.isoformat())
    # If tomorrow has changed in this same run, it will get its own full post.
    # Do not append an archive or an unpublished version to today's notice.
    if (
        publication is None or sent_at is None or sent_at > now
        or sent_at.date() != date or publication.get("slots") != slots
    ):
        return None
    return {"date": next_date.isoformat(), "slots": list(slots)}


def append_tomorrow_preview(message, date, now, history, tomorrow):
    preview = published_tomorrow_preview(date, now, history, tomorrow)
    if preview is None:
        return message
    return append_verified_preview(message, preview)


def append_verified_preview(message, preview):
    next_date = datetime.fromisoformat(preview["date"]).date()
    intervals = outage_intervals(preview["slots"])
    lines = [f"📅 Завтра, {next_date:%d.%m.%y}"]
    if intervals:
        lines.extend(f"🔴 {format_time(start)}–{format_time(end)}" for start, end in intervals)
    else:
        lines.append("🟢 Відключення не заплановані.")
    return message + "\n\n" + "\n".join(lines)


def recently_published(history, date_key, start, now):
    publication = history.get("_schedule_publications", {}).get(date_key)
    if not isinstance(publication, dict):
        return False
    try:
        sent_at = datetime.fromisoformat(publication["sent_at"])
        age = (now - sent_at).total_seconds()
    except (KeyError, ValueError, TypeError):
        return False
    if not 0 <= age <= RECENT_PUBLICATION_MINUTES * 60:
        return False
    # The published schedule must include an outage with the same start.
    return any(
        published_start == start
        for published_start, _ in outage_intervals(publication.get("slots"))
    )


def check_reminders(schedules, history, sender, persist, now=None):
    """Send at most one reminder per outage start, independently per channel."""
    # schedules contains only newly verified official schedules for this run.
    for date_key, slots in sorted(schedules.items()):
        date = datetime.fromisoformat(date_key).date()
        for start, end in outage_intervals(slots):
            current = now if now is not None else datetime.now(KYIV)
            starts_at = datetime(
                date.year, date.month, date.day, tzinfo=KYIV
            ) + timedelta(minutes=start)
            seconds = (starts_at.timestamp() - current.timestamp())
            if not 0 < seconds <= REMINDER_MINUTES * 60:
                continue

            if start == 0:
                previous_date = (date - timedelta(days=1)).isoformat()
                previous = schedules.get(previous_date)
                # Do not announce a continuation across midnight as a new outage.
                if not isinstance(previous, list) or len(previous) != 48 or previous[-1]:
                    print("Нагадування: початок опівночі не підтверджено")
                    continue

            key = f"{date_key}T{format_time(start)}"
            if key in history.get("_reminders", {}):
                print(f"Нагадування {key}: вже оброблено")
                continue

            if recently_published(history, date_key, start, current):
                print(f"Нагадування {key}: пропущено — графік опубліковано за останні 30 хв")
                if sender is not None:
                    # Keep the suppression for this interval even if 30 minutes
                    # pass before the next run. This is not a sent reminder.
                    history.setdefault("_reminders", {})[key] = {
                        "status": "suppressed",
                        "at": current.isoformat()
                    }
                    prune_reminder_history(history, current)
                    persist()
                continue

            message = create_reminder(ceil(seconds / 60), start, end)
            if publish(message, sender):
                sent_at = now if now is not None else datetime.now(KYIV)
                history.setdefault("_reminders", {})[key] = {
                    "status": "sent",
                    "at": sent_at.isoformat()
                }
                prune_reminder_history(history, sent_at)
                persist()


def check_restore_reminders(schedules, history, sender, persist, now=None, *, telegram_html=False):
    """Remind once per verified outage end, separately for each channel."""
    for date_key, slots in sorted(schedules.items()):
        date = datetime.fromisoformat(date_key).date()
        midnight = datetime(date.year, date.month, date.day, tzinfo=KYIV)
        for start, end in outage_intervals(slots):
            current = now if now is not None else datetime.now(KYIV)
            starts_at = midnight + timedelta(minutes=start)
            ends_at = midnight + timedelta(minutes=end)
            seconds = ends_at.timestamp() - current.timestamp()
            if current.timestamp() < starts_at.timestamp() or not 0 < seconds <= REMINDER_MINUTES * 60:
                continue

            if end == 1440:
                # A day boundary alone is not a confirmed restoration.
                next_date = (date + timedelta(days=1)).isoformat()
                following = schedules.get(next_date)
                if not valid_schedule_slots(following) or following[0] != 0:
                    print("Увімкнення опівночі не підтверджено; нагадування пропущено")
                    continue

            # Normalize midnight to the next date and 00:00 for deduplication.
            key = ends_at.strftime("%Y-%m-%dT%H:%M")
            if key in history.get("_restore_reminders", {}):
                print(f"Нагадування про увімкнення {key}: вже надіслано")
                continue

            message = create_restore_reminder(
                ceil(seconds / 60), end % 1440, telegram_html=telegram_html
            )
            if publish(message, sender):
                sent_at = now if now is not None else datetime.now(KYIV)
                history.setdefault("_restore_reminders", {})[key] = {
                    "status": "sent",
                    "at": sent_at.isoformat()
                }
                prune_reminder_history(history, sent_at)
                persist()


def create_emergency_message(emergency):
    if emergency:
        return (
            "⚠️ Аварійний режим\n\n"
            "Волиньобленерго повідомляє про аварійний режим.\n"
            "Можливі відключення поза графіком."
        )
    else:
        return (
            "ℹ️ Аварійний режим Волиньобленерго більше не активний."
        )


def send_telegram_emergency(message, token, chat_id):
    # Only the introductory emergency heading is bold. Escape plain text first.
    text = escape(message)
    heading = "⚠️ Аварійний режим\n\n"
    if text.startswith(heading):
        text = "⚠️ <b>Аварійний режим</b>\n\n" + text[len(heading):]
    send_telegram(text, token, chat_id, parse_mode="HTML")


def check_emergency(operator, state, sender, persist, group=DEFAULT_GROUP):
    emergency = operator.get("hasEmergency")

    if not isinstance(emergency, bool):
        print("Аварійний статус невідомий")
        return

    previous = state.get("_emergency")

    print("Аварійний режим:", emergency)

    if previous == emergency:
        return

    if previous is None and not emergency:
        if sender:
            state["_emergency"] = False
            persist()

        return

    message = create_emergency_message(emergency)

    if publish(message, sender):
        state["_emergency"] = emergency
        persist()


def select_schedule(official, cached, lapka, updated, monitor):
    # Джерело має підтвердити конкретну добу. Архів не є доказом актуальності.
    status = monitor.get("status", "unknown")
    if status == "verified" and official is not None:
        if cached is not None:
            old = datetime.fromisoformat(cached["updated"])
            new = datetime.fromisoformat(official["updated"])
            if new < old or (new == old and official["slots"] != cached["slots"]):
                return None, "Заблоковано: старіша або суперечлива офіційна версія"
        return official, "Офіційний"
    if status != "absent":
        return None, "Заблоковано: актуальність графіка не підтверджена"
    if cached is not None or monitor.get("previously_available", True):
        return None, "Офіційний графік зник; архів і резерв не публікуємо"
    if lapka is not None:
        return {"slots": lapka, "updated": updated, "source": "lapka"}, "Резерв: Лапка, офіційного графіка ще немає"
    return None, "Немає графіка"


def valid_lapka_updated(updated, now):
    if not isinstance(updated, str):
        return False
    try:
        value = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=KYIV)
        return value <= now
    except (ValueError, TypeError, OverflowError):
        return False


def send_monitor_watchdog(message, group=DEFAULT_GROUP):
    # Якщо задані окремі секрети адміністратора, попередження йде приватно.
    # Не використовуємо виробничий CHANNEL як запасну адресу.
    token = os.environ.get("MONITOR_ALERT_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("MONITOR_ALERT_CHAT_ID", "").strip()
    digits = chat_id.removeprefix("-")
    if not token or not digits.isascii() or not digits.isdecimal():
        return False
    # Службові сповіщення не повинні потрапляти в жоден канал.
    if int(chat_id) <= 0:
        return False
    if group != DEFAULT_GROUP:
        message = f"Група {group}\n\n{message}"
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=15, allow_redirects=False
        )
        return response.status_code == 200 and response.json().get("ok") is True
    except Exception:
        # Не виводити URL або токен зі службового винятку.
        return False


def monitor_watchdog(state, now, heartbeat_age, statuses, persist, group=DEFAULT_GROUP):
    # Контролюємо саме зникнення/пошкодження стану монітора, а не окремі
    # помилки джерела: про останні сповіщає сам cloud_monitor.py.
    age_limit = 10 * 60
    unavailable = (
        heartbeat_age is None or heartbeat_age > age_limit
        or any(s.get("status") in ("unknown", "stale") for s in statuses.values())
    )
    previous = state.get("_monitor_watchdog", {})
    if not unavailable:
        if previous.get("last_alert_at"):
            message = "✅ Контроль монітора | Свіжий стан знову доступний."
            print(message)
            if not send_monitor_watchdog(message, group):
                print("Відновлення: службовий Telegram недоступний або не налаштований")
                # Залишаємо запис, щоб повторити повідомлення після відновлення Telegram.
                if previous.get("reported_via") == "telegram":
                    return False
        if previous:
            state.pop("_monitor_watchdog", None)
            persist()
        return False

    def elapsed(value):
        try:
            if not isinstance(value, str):
                return None
            duration = (now - datetime.fromisoformat(value)).total_seconds()
            return duration if duration >= 0 else None
        except (ValueError, TypeError, OverflowError):
            return None

    if elapsed(previous.get("since")) is None:
        duration = heartbeat_age if heartbeat_age is not None and heartbeat_age > age_limit else 0
        previous = {"since": (now - timedelta(seconds=duration)).isoformat()}
        state["_monitor_watchdog"] = previous
        persist()

    duration = elapsed(previous["since"])
    last_alert = elapsed(previous.get("last_alert_at"))
    if duration < MONITOR_ALERT_SECONDS or (last_alert is not None and last_alert < 60 * 60):
        return False

    message = (
        "⚠️ Контроль монітора | Немає актуального стану "
        f"протягом {int(duration // 60)} хв. "
        "Непідтверджені графіки заблоковано."
    )
    print(message)
    delivered = send_monitor_watchdog(message, group)
    previous["last_alert_at"] = now.isoformat()
    previous["reported_via"] = "telegram" if delivered else "github"
    state["_monitor_watchdog"] = previous
    persist()
    # Якщо службовий Telegram недоступний, GitHub повідомить про цей запуск.
    return not delivered



def lapka_watchdog(state, now, error, persist, group=DEFAULT_GROUP):
    """Track consecutive failed checks; True means GitHub fallback is needed."""
    key = "_lapka_watchdog"
    previous = state.get(key, {})
    if not isinstance(previous, dict):
        previous = {}

    def elapsed(value):
        try:
            if not isinstance(value, str):
                return None
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is None:
                return None
            seconds = (now - timestamp).total_seconds()
            return seconds if seconds >= 0 else None
        except (ValueError, TypeError, OverflowError):
            return None

    # A successful check ends this outage. A recovery notice is necessary
    # only when an alert was attempted (Telegram or GitHub fallback).
    if error is None:
        if not previous:
            return False
        if not previous.get("last_alert_at"):
            state.pop(key, None)
            persist()
            print("Лапка | Дані знову доступні; збій був короткочасним")
            return False

        first_recovery = not previous.get("recovered_at")
        if first_recovery:
            previous["recovered_at"] = now.isoformat()
            state[key] = previous
            persist()
        last_attempt = elapsed(previous.get("last_recovery_attempt_at"))
        if last_attempt is not None and last_attempt < LAPKA_RECOVERY_RETRY_SECONDS:
            print("Лапка | Відновлено; службове повідомлення очікує повторної спроби")
            return False

        message = "✅ Лапка Світла | Роботу відновлено. Дані знову проходять перевірку."
        print(message)
        delivered = send_monitor_watchdog(message, group)
        if delivered:
            state.pop(key, None)
        else:
            previous["last_recovery_attempt_at"] = now.isoformat()
            state[key] = previous
            print("Лапка | Не вдалося надіслати службове повідомлення про відновлення")
        persist()
        return not delivered

    duration = elapsed(previous.get("since"))
    if duration is None or previous.get("recovered_at"):
        # A new failure after a valid check is a new incident, even if
        # the previous recovery notification could not be delivered.
        previous = {"since": now.isoformat(), "reason": error}
        state[key] = previous
        persist()
        duration = 0
    elif previous.get("reason") != error:
        previous["reason"] = error
        state[key] = previous
        persist()

    print(f"Лапка | Послідовні помилки: {int(duration // 60)} хв; причина: {error}")
    last_alert = elapsed(previous.get("last_alert_at"))
    if duration < LAPKA_ALERT_SECONDS:
        print("Лапка | Очікування 10 хв перед службовим сповіщенням")
        return False
    if last_alert is not None and last_alert < LAPKA_REPEAT_SECONDS:
        print("Лапка | Повторне сповіщення не потрібне")
        return False

    message = (
        "⚠️ Лапка Світла | Дані не проходять перевірку "
        f"протягом {int(duration // 60)} хв.\n"
        f"Причина: {error}.\n"
        "Офіційні підтверджені графіки обробляються незалежно. "
        "Нагадування заблоковані, якщо аварійний статус невідомий."
    )
    print(message)
    delivered = send_monitor_watchdog(message, group)
    previous["last_alert_at"] = now.isoformat()
    previous["reported_via"] = "telegram" if delivered else "github"
    state[key] = previous
    persist()
    if not delivered:
        print("Лапка | Службовий Telegram недоступний; резервне сповіщення GitHub")
    return not delivered


def production_destinations(group):
    """Never fall back to group 3.1 destinations for a new group."""
    if group == DEFAULT_GROUP:
        return CHANNEL, os.environ.get("VIBER_CHANNEL_TOKEN"), os.environ.get("VIBER_SENDER_ID")
    if group != "5.1":
        raise ValueError("Невідома група")
    chat = os.environ.get("TELEGRAM_CHAT_ID_5_1", "").strip()
    token = os.environ.get("VIBER_CHANNEL_TOKEN_5_1", "").strip()
    sender = os.environ.get("VIBER_SENDER_ID_5_1", "").strip()
    if not (chat.startswith("-100") and chat[1:].isascii() and chat[1:].isdecimal()
            and len(chat) > 4 and int(chat) != CHANNEL):
        raise SystemExit("Група 5.1: потрібен окремий TELEGRAM_CHAT_ID_5_1 (ID каналу -100...)")
    if not token or not sender:
        raise SystemExit("Група 5.1: потрібні VIBER_CHANNEL_TOKEN_5_1 та VIBER_SENDER_ID_5_1")
    if token in (os.environ.get("VIBER_CHANNEL_TOKEN", "").strip(),
                 os.environ.get("VIBER_TEST_CHANNEL_TOKEN", "").strip()):
        raise SystemExit("Група 5.1: Viber-токен має бути окремим")
    return int(chat), token, sender


def main():
    api_key = os.environ.get("LAPKA_API_KEY")
    token = os.environ.get("TELEGRAM_BOT_TOKEN")

    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--fetch-lapka", metavar="PATH",
                        help="Отримати спільний регіональний знімок і завершити запуск")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--group", choices=SUPPORTED_GROUPS, default=DEFAULT_GROUP)
    parser.add_argument("--mode", choices=("normal", "check", "today", "tomorrow", "both", "test-today", "test-tomorrow", "test-both", "test-viber-today", "test-viber-tomorrow", "test-viber-both", "test-reminder", "test-viber-reminder", "test-restore-reminder", "test-viber-restore-reminder", "test-emergency", "test-viber-emergency", "test-dual", "test-viber-dual"), default="normal")
    args = parser.parse_args()
    if args.fetch_lapka is not None:
        save_lapka_snapshot(api_key, args.fetch_lapka)
        return
    group = args.group
    state_path = group_state_file(group)
    dry_run = args.dry_run or args.mode == "check"
    print("Група:", group, flush=True)
    print("Режим запуску:", args.mode)
    test_mode = args.mode.startswith("test-")
    viber_test = args.mode.startswith("test-viber-")
    mode = args.mode.removeprefix("test-viber-") if viber_test else args.mode.removeprefix("test-")
    test_viber_token = os.environ.get("VIBER_TEST_CHANNEL_TOKEN", "").strip()
    test_viber_id = os.environ.get("VIBER_TEST_SENDER_ID", "").strip()
    images_token = os.environ.get("IMAGES_REPO_TOKEN", "").strip()
    if viber_test and (
        not all((test_viber_token, test_viber_id))
        or (mode not in ("reminder", "restore-reminder", "emergency") and not images_token)
        or test_viber_token in (
            os.environ.get("VIBER_CHANNEL_TOKEN", "").strip(),
            os.environ.get("VIBER_CHANNEL_TOKEN_5_1", "").strip()
        )
        or test_viber_id == os.environ.get("VIBER_SENDER_ID")
    ):
        raise SystemExit("Viber тест: потрібні окремі тестові секрети (для графіків також IMAGES_REPO_TOKEN)")
    test_chat = os.environ.get("TELEGRAM_TEST_CHAT_ID", "").strip()
    if test_mode and not viber_test and (not token or not test_chat.isascii() or not test_chat.isdecimal() or int(test_chat) <= 0):
        raise SystemExit("Тест: потрібні токен і додатний числовий TELEGRAM_TEST_CHAT_ID")
    # Режим check і особисті тести не потребують адрес нових каналів.
    production_chat = None
    viber_token, viber_id = None, None
    if not test_mode and not dry_run:
        if group != DEFAULT_GROUP:
            if os.environ.get("GROUP_5_1_ENABLED", "").lower() != "true":
                raise SystemExit("Група 5.1: автоматичні публікації ще не ввімкнено")
            if not token or not images_token:
                raise SystemExit("Група 5.1: потрібні TELEGRAM_BOT_TOKEN та IMAGES_REPO_TOKEN")
        production_chat, viber_token, viber_id = production_destinations(group)
    test_label = "Тестове повідомлення" if group == DEFAULT_GROUP else f"Тестове повідомлення | Група {group}"
    if test_mode and mode == "reminder":
        # Fixed sample, isolated from production history and all schedule APIs.
        message = create_reminder(15, 18 * 60 + 30, 20 * 60 + 30)
        message += "\n\n" + test_label
        sender = (
            (lambda text: send_viber(text, test_viber_token, test_viber_id))
            if viber_test else
            (lambda text: send_telegram(text, token, test_chat))
        )
        publish(message, None if dry_run else sender)
        return

    if test_mode and mode == "restore-reminder":
        # Fixed sample: no schedule API calls, production history or images.
        message = create_restore_reminder(14, 16 * 60)
        message += "\n\n" + test_label
        sender = (
            (lambda text: send_viber(text, test_viber_token, test_viber_id))
            if viber_test else
            (lambda text: send_telegram(
                create_restore_reminder(14, 16 * 60, telegram_html=True)
                + "\n\n" + escape(test_label),
                token, test_chat, parse_mode="HTML"
            ))
        )
        publish(message, None if dry_run else sender)
        return

    if test_mode and mode == "emergency":
        # The same formatter as production, but no real status or history.
        sender = (
            (lambda text: send_viber(text, test_viber_token, test_viber_id))
            if viber_test else
            (lambda text: send_telegram_emergency(text, token, test_chat))
        )
        for emergency in (True, False):
            message = create_emergency_message(emergency) + "\n\n" + test_label
            publish(message, None if dry_run else sender)
        return

    if test_mode and mode == "dual":
        # Isolated fixed sample, clearly marked as TEST. Does not access the
        # schedule APIs, production history, admin alerts or live channels.
        sample_now = datetime(2026, 12, 16, 21, 44, tzinfo=KYIV)
        sample_slots = [0] * 25 + [1] * 7 + [0] * 7 + [1] * 5 + [0] * 4
        old_slots = [0] * 25 + [1] * 7 + [0] * 7 + [1] * 7 + [0] * 2
        preview = {
            "date": (sample_now.date() + timedelta(days=1)).isoformat(),
            "slots": [0] * 28 + [1] * 5 + [0] * 15
        }
        message = create_message(
            sample_now.date(), sample_slots, "21:41", changed=True,
            now=sample_now, previous_slots=old_slots
        )
        message = "🧪 " + test_label + "\n\n" + append_verified_preview(message, preview)
        sender = (
            (lambda text: send_viber_photo(
                text, test_viber_token, test_viber_id, sample_slots, images_token,
                test=True, dual_preview=preview
            )) if viber_test else
            (lambda text: send_telegram_photo(
                text, token, test_chat, sample_slots, source="official", dual_preview=preview
            ))
        )
        delivery = []
        publish(message, None if dry_run else sender, on_result=delivery.append)
        if not dry_run:
            if not delivery or delivery[0] is not True:
                raise SystemExit("Тест: подвійне зображення не підтверджено; перевір резервний текст")
            print("Тест: подвійне зображення підтверджено")
        return

    state = {} if mode == "check" else load_state(state_path)
    errors = []
    queue, operator = {}, {}
    lapka_error = None
    updated = "невідомо"
    if not api_key or not api_key.strip():
        # Відсутність секрету — помилка конфігурації, а не збій джерела.
        errors.append("Лапка: не задано LAPKA_API_KEY")
        lapka_error = "Не задано LAPKA_API_KEY"
        print("Лапка недоступна:", lapka_error)
        now = datetime.now(KYIV)
    else:
        try:
            data = get_data(api_key, group)
            # Одна дата для валідації Лапки та подальшого вибору графіків.
            now = datetime.now(KYIV)
            region, operator, queue = validate_lapka_data(data, now, group)
            updated = operator.get("updatedAt") or region.get("updatedAt") or "невідомо"
            if not isinstance(operator.get("hasEmergency"), bool):
                lapka_error = "Аварійний статус невідомий"
                print("Лапка |", lapka_error)
        except (RuntimeError, ValueError, TypeError) as error:
            lapka_error = str(error)
            print("Лапка недоступна:", lapka_error)
            # Не довіряємо застарілій черзі або аварійному статусу.
            queue, operator, updated = {}, {}, "невідомо"
            now = datetime.now(KYIV)
    today = now.date()
    # Один файл містить і свіжість, і перевірений графік: їх не можна змішати
    # з різними комітами архіву. Помилка однієї дати не блокує іншу.
    from official_source import get_official_monitor, MAX_AGE_SECONDS
    monitor_status = {}
    heartbeat_age = None
    try:
        official, monitor_status, heartbeat_age = get_official_monitor(now, group)
    except (requests.RequestException, ValueError, RuntimeError, TypeError) as error:
        print("Стан офіційного монітора невідомий:", type(error).__name__, str(error))
        official = {}
    if heartbeat_age is not None:
        print(f"Монітор: вік останньої перевірки {round(heartbeat_age)} сек")
    if heartbeat_age is None or heartbeat_age > MAX_AGE_SECONDS:
        print("ПОПЕРЕДЖЕННЯ: немає свіжого стану монітора; непідтверджені графіки заблоковано")

    if mode == "check":
        # Не торкаємося історії, каналів або службових сповіщень.
        keys = [(today + timedelta(days=offset)).isoformat() for offset in (0, 1)]
        healthy = (
            heartbeat_age is not None and heartbeat_age <= MAX_AGE_SECONDS
            and all(monitor_status.get(key, {}).get("status") in ("verified", "absent") for key in keys)
        )
        for key in keys:
            status = monitor_status.get(key, {}).get("status", "unknown")
            if status == "verified" and key in official:
                slots = official[key]["slots"]
                intervals = ", ".join(f"{format_time(a)}–{format_time(b)}" for a,b in outage_intervals(slots))
                print(f"{group} | {key} | {intervals or 'Без відключень'}")
            else:
                print(f"{group} | {key} | {status}")
        if not healthy or lapka_error is not None or errors:
            raise SystemExit("Діагностика: джерела не пройшли перевірку")
        print("Діагностика: обидва джерела пройшли перевірку")
        return

    if test_mode:
        if viber_test:
            channels = [("Тестовий Viber", state.get("_viber", {}), None if dry_run else
                         lambda message: send_viber(message, test_viber_token, test_viber_id))]
        else:
            channels = [("Особистий Telegram", state, None if dry_run else
                         lambda message: send_telegram(message, token, test_chat))]
        def persist():
            pass
    else:
        channels = []
        if token and production_chat is not None:
            channels.append(("Telegram", state, lambda message: send_telegram(message, token, production_chat)))
        if viber_token and viber_id:
            channels.append(("Viber", state.setdefault("_viber", {}),
                             lambda message: send_viber(message, viber_token, viber_id)))
        elif not dry_run and (viber_token or viber_id or os.environ.get("GITHUB_ACTIONS") == "true"):
            errors.append("Viber: неповні налаштування")
        if not dry_run and not token and os.environ.get("GITHUB_ACTIONS") == "true":
            errors.append("Telegram: відсутній токен")
        if not channels:
            channels.append(("Тест", state, None))

        if dry_run:
            channels = [(name, history, None) for name, history, sender in channels]

        def persist():
            if not dry_run:
                save_state(state, state_path)

        if mode == "normal" and not dry_run:
            if monitor_watchdog(state, now, heartbeat_age, monitor_status, persist, group):
                errors.append("Контроль монітора: немає свіжого стану; службовий Telegram недоступний")
            if lapka_watchdog(state, now, lapka_error, persist, group):
                errors.append("Контроль Лапки: службовий Telegram недоступний")

        for name, history, sender in channels:
            print(f"\nАварійний режим: {name}")
            try:
                emergency_sender = sender
                if sender is not None and name == "Telegram":
                    emergency_sender = lambda message: send_telegram_emergency(
                        message, token, production_chat
                    )
                check_emergency(operator, history, emergency_sender, persist, group)
            except RuntimeError as error:
                errors.append(f"{name}: {error}")

    received = 0
    reminder_schedules = {}

    # Використовуємо той самий підтверджений знімок і той самий захист від
    # старіших/суперечливих графіків, що й для повноцінних публікацій.
    tomorrow_key = (today + timedelta(days=1)).isoformat()
    tomorrow_preview, _ = select_schedule(
        official.get(tomorrow_key), state.get("_official", {}).get(tomorrow_key),
        None, updated, monitor_status.get(tomorrow_key, {})
    )

    for day, offset in [("today", 0), ("tomorrow", 1)]:
        if mode not in ("normal", "both", day):
            continue
        force = mode != "normal"
        print(f"\nПеревірка: {day}")

        date = today + timedelta(days=offset)
        key = date.isoformat()

        lapka = convert_slots(queue.get(f"{day}Slots"))
        if lapka is not None and (
            queue.get(f"{day}OffMinutes") != sum(lapka)*30
            or not valid_lapka_updated(updated, now)
        ):
            lapka = None
        cache = state.setdefault("_official", {})
        chosen, reason = select_schedule(
            official.get(key), cache.get(key), lapka, updated,
            monitor_status.get(key, {})
        )
        print("Вибір:", reason)
        if chosen is None:
            print("Графік відсутній; публікація пропущена")
            continue
        if chosen["source"] == "official" and cache.get(key) != chosen:
            cache[key] = chosen
            persist()
        slots = chosen["slots"]
        if mode == "normal" and reason == "Офіційний":
            reminder_schedules[key] = slots
        display_updated = chosen["updated"]
        if chosen["source"] == "official":
            display_updated = datetime.fromisoformat(display_updated).strftime("%H:%M")

        received += 1

        for name, history, sender in channels:
            print(f"Канал: {name}")
            try:
                previous_slots = history.get(key)

                if force:
                    print("Примусова публікація")

                # Реальна зміна майбутніх інтервалів має пріоритет над
                # ранковим повтором; повтор потрібен тільки коли нової
                # повноцінної публікації інакше не було б.
                same_slots = previous_slots == slots
                only_past_changed = False
                if (
                    not force
                    and not same_slots
                    and date == today
                    and valid_schedule_slots(previous_slots)
                ):
                    current_slot = get_current_slot(date, now)
                    only_past_changed = previous_slots[current_slot:] == slots[current_slot:]

                morning_repost = (
                    mode == "normal"
                    and reason == "Офіційний"
                    and (same_slots or only_past_changed)
                    and morning_repost_due(history, date, now, slots)
                )

                if morning_repost:
                    print("Ранкова публікація: вчорашній графік перекрив графік на сьогодні")
                elif not force and same_slots:
                    print("Графік не змінився")
                    continue
                elif only_past_changed:
                    print("Змінилися лише минулі відключення. Публікація не потрібна.")
                    if sender:
                        history[key] = slots
                        persist()
                    continue

                changed = not morning_repost and key in history and previous_slots != slots
                message = create_message(
                    date,
                    slots,
                    display_updated,
                    changed=changed,
                    now=now,
                    previous_slots=previous_published_slots(history, key)
                )
                preview = published_tomorrow_preview(date, now, history, tomorrow_preview)
                if preview is not None:
                    message = append_verified_preview(message, preview)

                # A dual image is warranted only by a real update to today's
                # already published schedule AFTER tomorrow was published.
                # No double image for the first schedule, a morning repeat,
                # a forced repost with identical slots, or tomorrow's own update.
                remaining = has_remaining_outages(date, slots, now)
                dual_preview = (
                    preview if changed and valid_schedule_slots(previous_slots)
                    and preview is not None and (remaining or any(preview["slots"]))
                    else None
                )
                if dual_preview is not None:
                    print("Подвійний графік: сьогодні та завтра")
                want_image = remaining or dual_preview is not None
                schedule_sender = sender
                if sender is not None and name in ("Telegram", "Особистий Telegram"):
                    chat_id = test_chat if test_mode else production_chat
                    source = chosen["source"]
                    # The primary schedule date, not the presence of a tomorrow preview,
                    # determines whether this publication gets the share button.
                    button_kwargs = {"reply_markup": telegram_share_markup(group)} if day == "tomorrow" else {}
                    if want_image:
                        schedule_sender = lambda text: send_telegram_photo(
                            text, token, chat_id, slots, source=source, dual_preview=dual_preview,
                            **button_kwargs
                        )
                    else:
                        schedule_sender = lambda text: send_telegram(
                            text, token, chat_id, source=source, **button_kwargs
                        )
                elif sender is not None and want_image:
                    if name == "Тестовий Viber":
                        schedule_sender = lambda text: send_viber_photo(
                            text, test_viber_token, test_viber_id, slots, images_token,
                            test=True, dual_preview=dual_preview
                        )
                    elif name == "Viber":
                        schedule_sender = lambda text: send_viber_photo(
                            text, viber_token, viber_id, slots, images_token, dual_preview=dual_preview
                        )
                if test_mode and group != DEFAULT_GROUP:
                    message = "🧪 " + test_label + "\n\n" + message
                delivery = []
                if publish(message, schedule_sender, on_result=delivery.append):
                    history[key] = slots
                    if not test_mode:
                        # A successful text fallback does not count as a dual image.
                        confirmed_dual = dual_preview if delivery and delivery[0] is True else None
                        if dual_preview is not None:
                            if confirmed_dual is not None:
                                print("Подвійне зображення підтверджено")
                            else:
                                print("Подвійне зображення не підтверджено; ранковий повтор за потреби")
                        remember_schedule_publication(
                            history, key, slots, datetime.now(KYIV), dual_preview=confirmed_dual
                        )
                    persist()

            except RuntimeError as error:
                errors.append(f"{name}: {error}")


    if mode == "normal" and not test_mode:
        print("\n=== Нагадування ===")
        if operator.get("hasEmergency") is not False:
            print("Нагадування пропущено: аварійний режим або його статус невідомий")
        elif not reminder_schedules:
            print("Нагадування пропущено: офіційний графік не підтверджено")
        else:
            for name, history, sender in channels:
                print(f"Канал: {name}")
                try:
                    check_reminders(reminder_schedules, history, sender, persist)
                except (RuntimeError, ValueError) as error:
                    errors.append(f"{name}: нагадування: {error}")

                # Independently check scheduled restoration; failures of the
                # outage-start notice must not prevent this separate reminder.
                restore_sender = sender
                html = sender is not None and name == "Telegram"
                if html:
                    restore_sender = lambda message: send_telegram(
                        message, token, production_chat, parse_mode="HTML"
                    )
                try:
                    check_restore_reminders(
                        reminder_schedules, history, restore_sender, persist,
                        telegram_html=html
                    )
                except (RuntimeError, ValueError) as error:
                    errors.append(f"{name}: нагадування про увімкнення: {error}")

    expected = 1 if mode in ("today", "tomorrow") else 2
    print(f"\nОтримано графіків: {received}/{expected}")

    for error in errors:
        print("ПОМИЛКА:", error)

    # Непідтверджений або відсутній графік — очікуваний стан джерела.
    # Про тривалі збої сповіщають монітор та окремий контроль Лапки.
    if (mode != "normal" and received != expected) or errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
