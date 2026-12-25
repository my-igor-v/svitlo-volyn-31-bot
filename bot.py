
import requests
from copy import deepcopy
from threading import Event, Lock
from state_storage import StateError, read_state, save_checkpoint
from delivery_worker import direct, run_platforms
from admin_alerts import AdminIO, Router, diagnostic, observe, platform_switches
from delivery import DeliveryError, Policy, Result, post, telegram_confirmed, viber_confirmed
import os
import json
from html import escape
from urllib.parse import urlencode
from time import monotonic, perf_counter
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
    return read_state(STATE_FILE if path is None else path, allow_partial=True)


def save_state(state, path=None):
    save_checkpoint(state, STATE_FILE if path is None else path)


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


def read_lapka_snapshot(path, *, timing=None):
    try:
        snapshot = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
            raise ValueError("schema")
        fetched_at = datetime.fromisoformat(snapshot["fetched_at"])
        if fetched_at.tzinfo is None:
            raise ValueError("timezone")
        age = datetime.now(KYIV).timestamp() - fetched_at.timestamp()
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
    if timing is not None:
        timing["expires"] = fetched_at.timestamp() + LAPKA_SNAPSHOT_MAX_AGE_SECONDS
    return snapshot["data"]


def get_data(api_key, group=DEFAULT_GROUP, *, timing=None):
    if group not in SUPPORTED_GROUPS:
        raise ValueError("Невідома група")
    snapshot_path = os.environ.get("LAPKA_SNAPSHOT_FILE")
    if snapshot_path is not None:
        # У GitHub Actions навіть відсутній/пошкоджений знімок НЕ є
        # підставою для додаткового запиту або переходу на старий API.
        if not snapshot_path:
            raise RuntimeError("Не задано шлях до спільного знімка Лапки")
        data = read_lapka_snapshot(snapshot_path, timing=timing)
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


def split_schedule_caption(message):
    info = []
    caption_lines = []
    for line in message.splitlines():
        if line.startswith(("⏱", "⏳")):
            label, value = line[1:].lstrip("\ufe0f ").split(": ", 1)
            kind = "total" if line.startswith("⏳") else ("restore" if "увімкнення" in label else "off")
            info.append((kind, label + ": ", value))
        else:
            caption_lines.append(line)
    return info, caption_lines


def create_schedule_image(slots, info=(), *, viber=False):
    from schedule_image import encode, render_day

    if not valid_schedule_slots(slots):
        raise RuntimeError("Некоректні інтервали для зображення")
    if not any(slots):
        return None
    return encode(render_day(slots, info), viber=viber)


def create_dual_schedule_image(slots, info, preview, *, now=None, viber=False):
    from schedule_image import encode, render_pair

    tomorrow = preview.get("slots")
    if not valid_schedule_slots(slots) or not valid_schedule_slots(tomorrow):
        raise RuntimeError("Некоректні інтервали подвійного графіка")
    if not any(tomorrow):
        return create_schedule_image(slots, info, viber=viber)
    date = datetime.fromisoformat(preview["date"]).date()
    message = create_message(date, tomorrow, None, False, now=now)
    tomorrow_info, _ = split_schedule_caption(message)
    if not any(slots):
        return create_schedule_image(tomorrow, tomorrow_info, viber=viber)

    today_info = list(info)
    if not any(kind == "total" for kind, _, _ in today_info):
        value = f"{sum(slots) / 2:g}".replace(".", ",") + " год"
        today_info.append(("total", "Без світла за добу: ", value))
    rows = [(date - timedelta(days=1), slots, today_info), (date, tomorrow, tomorrow_info)]
    return encode(render_pair(rows), viber=viber)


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


def send_telegram_photo(message, token, chat_id, slots, *, source=None, dual_preview=None, reply_markup=None, now=None):
    fallback_kwargs = {"reply_markup": reply_markup} if reply_markup is not None else {}
    started = perf_counter()
    try:
        info, caption_lines = split_schedule_caption(message)
        photo = (
            create_dual_schedule_image(slots, info, dual_preview, now=now)
            if dual_preview is not None else create_schedule_image(slots, info)
        )
        caption = join_schedule_caption(caption_lines)
        if source is not None:
            caption = format_telegram_schedule(caption, source)
    except Exception as error:
        print(f"Генерація PNG: {type(error).__name__}; резервний текст")
        send_telegram(message, token, chat_id, source=source, **fallback_kwargs)
        return Result.SENT_FALLBACK
    print(f"Генерація PNG: {perf_counter()-started:.3f} с; {len(photo)} байт")
    started = perf_counter()
    data = {"chat_id": chat_id, "caption": caption, "show_caption_above_media": "true"}
    if reply_markup is not None:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    if source is not None:
        data["parse_mode"] = "HTML"
    try:
        post("tg", f"https://api.telegram.org/bot{token}/sendPhoto",
             data=data, files={"photo": ("schedule.png", photo, "image/png")}, timeout=30)
        return Result.SENT_PHOTO
    except DeliveryError as error:
        if not error.media:
            raise
        print(f"Фото відхилено ({error}); резервний текст")
        send_telegram(message, token, chat_id, source=source, **fallback_kwargs)
        return Result.SENT_FALLBACK
    finally:
        print(f"Запит sendPhoto: {perf_counter()-started:.3f} с")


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
    post("tg", f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=30)
    return Result.SENT_TEXT


def send_viber(message, token, sender_id):
    post("vb", "https://chatapi.viber.com/pa/post",
         headers={"X-Viber-Auth-Token": token},
         json={"auth_token": token, "from": sender_id, "type": "text", "text": message},
         timeout=30)
    return Result.SENT_TEXT


def send_viber_photo(message, token, sender_id, slots, images_token, *, test=False, dual_preview=None, now=None):
    if not images_token:
        print("Viber: IMAGES_REPO_TOKEN відсутній; резервний текст")
        send_viber(message, token, sender_id)
        return Result.SENT_FALLBACK

    from uuid import uuid4
    from base64 import b64encode
    from time import sleep
    started = perf_counter()
    try:
        info, caption_lines = split_schedule_caption(message)
        photo = (
            create_dual_schedule_image(slots, info, dual_preview, now=now, viber=True)
            if dual_preview is not None else create_schedule_image(slots, info, viber=True)
        )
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
        return Result.SENT_FALLBACK
    started = perf_counter()
    try:
        post("vb", "https://chatapi.viber.com/pa/post",
            headers={"X-Viber-Auth-Token": token},
            json={"auth_token": token, "from": sender_id, "type": "picture", "text": caption, "media": media},
            timeout=30, allow_redirects=False)
        return Result.SENT_PHOTO
    except DeliveryError as error:
        if not error.media:
            raise
        print(f"Viber фото відхилено ({error}); резервний текст")
    finally:
        print(f"Viber picture: {perf_counter()-started:.3f} с")
    send_viber(message, token, sender_id)
    return Result.SENT_FALLBACK


def publish(message, sender, *, on_result=None, policy=None, history=None, event=None, version=None, until=None):
    print(message)
    if sender is None:
        print("Тестовий режим. Повідомлення не надіслано.")
        return False
    try:
        result = (policy.run(history, event, version, lambda: sender(message), until=until)
                  if policy else sender(message))
    except (DeliveryError, StateError):
        raise
    except Exception as error:
        # Transport exceptions can include the request URL and credentials.
        raise DeliveryError(f"Збій доставки ({type(error).__name__})") from None
    if result not in (Result.SENT_TEXT, Result.SENT_PHOTO, Result.SENT_FALLBACK):
        raise DeliveryError("Непідтверджений результат", Result.UNKNOWN)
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
    publication = dict(history.get("_schedule_publications", {}).get(date_key, {}))
    publication.update(sent_at=now.isoformat(), slots=list(slots))
    previous_preview = publication.pop("dual_preview", {})
    if dual_preview is not None:
        # Only supplied after successful API acknowledgement of the dual image.
        publication["dual_preview"] = {
            **previous_preview,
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
            if publish(message, sender, policy=getattr(persist, "policy", None),
                       history=history, event=f"start:{key}", version=key, until=starts_at.timestamp()):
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
            if publish(message, sender, policy=getattr(persist, "policy", None),
                       history=history, event=f"restore:{key}", version=key, until=ends_at.timestamp()):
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
    return send_telegram(text, token, chat_id, parse_mode="HTML")


def check_emergency(operator, state, sender, persist, group=DEFAULT_GROUP):
    emergency = operator.get("hasEmergency")

    if not isinstance(emergency, bool):
        print("Аварійний статус невідомий")
        return

    previous = state.get("_emergency")

    print("Аварійний режим:", emergency)

    pending = state.get("_delivery_pending", {})
    if sender and "emergency" in pending and pending["emergency"]["version"] != emergency:
        pending.pop("emergency")
        persist()
    if previous == emergency:
        return

    if previous is None and not emergency:
        if sender:
            state["_emergency"] = False
            persist()

        return

    message = create_emergency_message(emergency)

    if publish(message, sender, policy=getattr(persist, "policy", None),
               history=state, event="emergency", version=emergency):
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


def send_admin(message, token, chat_id):
    post("tg", f"https://api.telegram.org/bot{token}/sendMessage",
         json={"chat_id": chat_id, "text": message}, timeout=15, allow_redirects=False)
    return Result.SENT_TEXT


def send_monitor_watchdog(message, group=DEFAULT_GROUP, *, policy=None, event=None, version=None):
    router = getattr(policy, "router", None)
    if router is not None:
        if group != DEFAULT_GROUP:
            message = f"Група {group}\n\n{message}"
        key = "_lapka_watchdog" if event.startswith("admin:lapka") else "_monitor_watchdog"
        preferred = policy.root.get(key, {}).get("reported_via") if event.endswith("-recovery") else "telegram"
        return router.notify(message, event, version, preferred)
    # Якщо задані окремі секрети адміністратора, попередження йде приватно.
    # Не використовуємо виробничий CHANNEL як запасну адресу.
    if not platform_switches(os.environ)["telegram"]:
        return False
    token = os.environ.get("MONITOR_ALERT_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("MONITOR_ALERT_CHAT_ID", "").strip()
    digits = chat_id.removeprefix("-")
    if not token or not digits.isascii() or not digits.isdecimal():
        return False
    # Службові сповіщення не повинні потрапляти в жоден канал.
    if len(digits) > 19 or int(chat_id) <= 0:
        return False
    if group != DEFAULT_GROUP:
        message = f"Група {group}\n\n{message}"
    def send():
        dispatch = getattr(policy, "dispatch", direct)
        return dispatch(send_admin, message, token, chat_id)

    try:
        if policy:
            policy.run(policy.root, event, version, send)
        else:
            send()
        return True
    except StateError:
        raise
    except DeliveryError as error:
        print(f"Службовий Telegram: {error}")
        return False
    except Exception as error:
        print(f"Службовий Telegram: {type(error).__name__}")
        return False


def pending_alert_due(state, event, previous, now):
    entry = state.get("_delivery_pending", {}).get(event)
    return (entry is not None and entry["version"] == previous.get("since")
            and entry["attempts"] == 1 and entry["next"] <= now.timestamp())


def monitor_watchdog(state, now, heartbeat_age, statuses, persist, group=DEFAULT_GROUP):
    # Контролюємо саме зникнення/пошкодження стану монітора, а не окремі
    # помилки джерела: про останні сповіщає сам cloud_monitor.py.
    age_limit = 10 * 60
    unavailable = (
        heartbeat_age is None or heartbeat_age > age_limit
        or any(s.get("status") in ("unknown", "stale") for s in statuses.values())
    )
    previous = state.get("_monitor_watchdog", {})
    obsolete = "admin:monitor-recovery" if unavailable else "admin:monitor"
    if state.get("_delivery_pending", {}).pop(obsolete, None):
        persist()
    if not unavailable:
        if previous.get("last_alert_at"):
            message = "✅ Контроль монітора | Свіжий стан знову доступний."
            print(message)
            if not send_monitor_watchdog(message, group, policy=getattr(persist, "policy", None),
                                        event="admin:monitor-recovery", version=previous.get("since")):
                print("Відновлення: службову доставку не підтверджено")
                # Залишаємо запис, щоб повторити повідомлення після відновлення Telegram.
                if "admin:monitor-recovery" in state.get("_delivery_pending", {}):
                    return True
                if previous.get("reported_via") in ("telegram", "viber"):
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
    if duration < MONITOR_ALERT_SECONDS or (last_alert is not None and last_alert < 60 * 60
            and not pending_alert_due(state, "admin:monitor", previous, now)):
        return False

    message = (
        "⚠️ Контроль монітора | Немає актуального стану "
        f"протягом {int(duration // 60)} хв. "
        "Непідтверджені графіки заблоковано."
    )
    print(message)
    delivered = send_monitor_watchdog(message, group, policy=getattr(persist, "policy", None),
                                        event="admin:monitor", version=previous.get("since"))
    previous["last_alert_at"] = now.isoformat()
    router = getattr(getattr(persist, "policy", None), "router", None)
    previous["reported_via"] = (router.last if router else "telegram") if delivered else "github"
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

    obsolete = "admin:lapka-recovery" if error is not None else "admin:lapka"
    if state.get("_delivery_pending", {}).pop(obsolete, None):
        persist()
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
        if (last_attempt is not None and last_attempt < LAPKA_RECOVERY_RETRY_SECONDS
                and not pending_alert_due(state, "admin:lapka-recovery", previous, now)):
            print("Лапка | Відновлено; службове повідомлення очікує повторної спроби")
            return False

        message = "✅ Лапка Світла | Роботу відновлено. Дані знову проходять перевірку."
        print(message)
        delivered = send_monitor_watchdog(message, group, policy=getattr(persist, "policy", None),
                                        event="admin:lapka-recovery", version=previous.get("since"))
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
    if (last_alert is not None and last_alert < LAPKA_REPEAT_SECONDS
            and not pending_alert_due(state, "admin:lapka", previous, now)):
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
    delivered = send_monitor_watchdog(message, group, policy=getattr(persist, "policy", None),
                                        event="admin:lapka", version=previous.get("since"))
    previous["last_alert_at"] = now.isoformat()
    router = getattr(getattr(persist, "policy", None), "router", None)
    previous["reported_via"] = (router.last if router else "telegram") if delivered else "github"
    state[key] = previous
    persist()
    if not delivered:
        print("Лапка | Службову доставку не підтверджено; діагностика GitHub")
    return not delivered


def production_destinations(group, errors):
    """Never fall back to group 3.1 destinations for a new group."""
    if group not in SUPPORTED_GROUPS:
        raise ValueError("Невідома група")
    enabled = platform_switches(os.environ)
    chat_id = CHANNEL if enabled["telegram"] else None
    suffix = "" if group == DEFAULT_GROUP else "_5_1"
    if enabled["telegram"] and group != DEFAULT_GROUP:
        chat = os.environ.get("TELEGRAM_CHAT_ID_5_1", "").strip()
        if (chat.startswith("-100") and 4 < len(chat) <= 20
                and chat[1:].isascii() and chat[1:].isdecimal() and int(chat) != CHANNEL):
            chat_id = int(chat)
        else:
            errors.append("Telegram: потрібен окремий TELEGRAM_CHAT_ID_5_1 (ID каналу -100...)")
            chat_id = None

    if not enabled["viber"]:
        return chat_id, None, None
    token = os.environ.get("VIBER_CHANNEL_TOKEN" + suffix, "").strip()
    sender = os.environ.get("VIBER_SENDER_ID" + suffix, "").strip()
    if not token or not sender:
        if group != DEFAULT_GROUP or token or sender or os.environ.get("GITHUB_ACTIONS") == "true":
            errors.append("Viber: неповні налаштування")
        return chat_id, None, None
    if (token == os.environ.get("VIBER_TEST_CHANNEL_TOKEN", "").strip()
            or (group != DEFAULT_GROUP and token == os.environ.get("VIBER_CHANNEL_TOKEN", "").strip())):
        errors.append("Viber: токен має бути окремим")
        return chat_id, None, None
    return chat_id, token, sender


GROUP_SECONDS = 120
FINALIZE_SECONDS = 15
NEXT_GROUP_SECONDS = 60


def delivery_deadline(started, budget, snapshot_remaining=None):
    deadline = started + min(GROUP_SECONDS, budget) - FINALIZE_SECONDS
    if snapshot_remaining is not None:
        # If the snapshot was already old at startup, still allow a short
        # independent official delivery window; never extend snapshot validity.
        deadline = min(deadline, monotonic() + max(15, snapshot_remaining - NEXT_GROUP_SECONDS))
    return deadline


def main():
    started = monotonic()
    try:
        return run_group(started)
    except StateError as error:
        raise SystemExit(f"Публікації зупинено: {error}") from None
    finally:
        print(f"Час виконання: {monotonic() - started:.2f} с", flush=True)


CONTROL_MODES = {
    prefix + mode for prefix in ("test-", "test-viber-")
    for mode in ("today", "dual", "reminder", "restore-reminder", "emergency")
}


def run_group(started, *, control_args=None):
    api_key = os.environ.get("LAPKA_API_KEY")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--fetch-lapka", metavar="PATH",
                        help="Отримати спільний регіональний знімок і завершити запуск")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--group", choices=SUPPORTED_GROUPS, default=DEFAULT_GROUP)
    parser.add_argument("--mode", choices=("normal", "check", "today", "tomorrow", "both", "test-today", "test-tomorrow", "test-both", "test-viber-today", "test-viber-tomorrow", "test-viber-both", "test-reminder", "test-viber-reminder", "test-restore-reminder", "test-viber-restore-reminder", "test-emergency", "test-viber-emergency", "test-dual", "test-viber-dual"), default="normal")
    args = parser.parse_args(control_args)
    sample_single = control_args is not None and args.mode in ("test-today", "test-viber-today")
    if control_args is not None and (args.fetch_lapka is not None or args.dry_run or
            args.mode not in CONTROL_MODES):
        raise SystemExit("Недозволений контрольний режим")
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
    errors = []
    production_chat = None
    viber_token, viber_id = None, None
    if not test_mode and not dry_run:
        if group != DEFAULT_GROUP:
            if os.environ.get("GROUP_5_1_ENABLED", "").lower() != "true":
                raise SystemExit("Група 5.1: автоматичні публікації ще не ввімкнено")
        enabled = platform_switches(os.environ)
        for name, active in enabled.items():
            if active is None:
                error = f"{name.upper()}_ENABLED: очікується true або false"
                errors.append(error)
                diagnostic(error, "error")
            elif not active:
                diagnostic(f"{group} | {name}: вимкнено", "notice")
        if not any(enabled.values()):
            if errors:
                raise SystemExit(1)
            return
        production_chat, viber_token, viber_id = production_destinations(group, errors)
        if enabled["telegram"] and not token and (group != DEFAULT_GROUP or os.environ.get("GITHUB_ACTIONS") == "true"):
            errors.append("Telegram: відсутній токен")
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

    if test_mode and (mode == "dual" or sample_single):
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
        if sample_single:
            preview = None
        else:
            message = append_verified_preview(message, preview)
        message = "🧪 " + test_label + "\n\n" + message
        sender = (
            (lambda text: send_viber_photo(
                text, test_viber_token, test_viber_id, sample_slots, images_token,
                test=True, dual_preview=preview, now=sample_now
            )) if viber_test else
            (lambda text: send_telegram_photo(
                text, token, test_chat, sample_slots, source="official", dual_preview=preview, now=sample_now
            ))
        )
        delivery = []
        publish(message, None if dry_run else sender, on_result=delivery.append)
        if not dry_run:
            if not delivery or delivery[0] != Result.SENT_PHOTO:
                if sample_single:
                    raise SystemExit("Тест: одиночне зображення не підтверджено")
                raise SystemExit("Тест: подвійне зображення не підтверджено; перевір резервний текст")
            print("Тест: одиночне зображення підтверджено" if sample_single else
                  "Тест: подвійне зображення підтверджено")
        return

    try:
        state = {} if mode == "check" else load_state(state_path)
    except StateError:
        if not test_mode:
            raise
        # Personal tests do not write or recover production history.
        print("Тест без доступу до робочої історії")
        state = {}
    blocked = getattr(state, "blocked", {})
    if test_mode and ("Viber" if viber_test else "Telegram") in blocked:
        state = {}
    elif not test_mode:
        errors.extend(f"{name}: історію ізольовано: {reason}" for name, reason in blocked.items())
    timing = {}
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
            data = get_data(api_key, group, timing=timing)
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
    lapka_expiry = timing.get("expires")
    current = datetime.now(KYIV).timestamp()
    if lapka_expiry is not None and current > lapka_expiry:
        queue, operator = {}, {}
        lapka_error = "Спільний знімок Лапки застарів під час перевірки джерел"
        print(lapka_error)
        lapka_expiry = None
    remaining = None
    if lapka_expiry is not None and group == DEFAULT_GROUP and os.getenv("LAPKA_NEXT_GROUP") == "1":
        remaining = lapka_expiry - current
        print(f"Лапка | До завершення актуальності {remaining:.1f} с")
    budget = min(GROUP_SECONDS, int(os.getenv("GROUP_BUDGET_SECONDS", GROUP_SECONDS)))
    deadline = delivery_deadline(started, budget, remaining)
    print(f"Бюджет черги {budget} с, до завершення доставок {max(0, deadline-monotonic()):.1f} с")
    if heartbeat_age is not None:
        print(f"Монітор: вік останньої перевірки {round(heartbeat_age)} сек")
    if heartbeat_age is None or heartbeat_age > MAX_AGE_SECONDS:
        print("ПОПЕРЕДЖЕННЯ: немає свіжого стану монітора; непідтверджені графіки заблоковано")

    # Recheck both monitor timestamps after the network request. Source selection
    # still uses the same health response for both dates.
    official_expiry = {}
    for date_key, status in monitor_status.items():
        if heartbeat_age is not None and "age_seconds" in status:
            expiry = now.timestamp() + MAX_AGE_SECONDS - max(heartbeat_age, status["age_seconds"])
            official_expiry[date_key] = expiry
            if current > expiry:
                status["status"] = "stale"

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
        # Production senders are bound to the platform process only after startup.
        names = []
        if token and production_chat is not None and "Telegram" not in blocked:
            names.append("Telegram")
        if viber_token and viber_id and "Viber" not in blocked:
            names.append("Viber")
        if dry_run:
            channels = [("Тест", state if "Telegram" not in blocked else state["_viber"], None)]

        write_failed = Event()

        def persist():
            if not dry_run:
                if write_failed.is_set():
                    raise StateError("Попередній запис історії не вдався")
                try:
                    save_state(state, state_path)
                except StateError:
                    write_failed.set()
                    raise
                except OSError:
                    write_failed.set()
                    raise StateError("Не вдалося зберегти історію черги") from None

        if not dry_run:
            peer = group_state_file("5.1" if group == DEFAULT_GROUP else DEFAULT_GROUP)
            try:
                peer_state = load_state(peer)
                limit = peer_state.get("_delivery_limits", {}).get("telegram", 0)
                if type(limit) not in (int, float):
                    raise StateError("Некоректний спільний ліміт")
            except (StateError, OSError, ValueError, AttributeError):
                print("Не вдалося перевірити спільний ліміт Telegram")
                limit = 0
                peer_state = {}
            shared_admin = os.environ.get("MONITOR_ALERT_BOT_TOKEN", "").strip() == token
            cleanup = Policy(state, persist, lambda: datetime.now(KYIV).timestamp())
            if enabled["telegram"] and "Telegram" not in blocked:
                cleanup.prune(state)
            if enabled["viber"] and "Viber" not in blocked:
                cleanup.prune(state.get("_viber", {}))

    schedules = []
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
        if chosen["source"] == "official" and any(
            cache.get(key, {}).get(field) != value for field, value in chosen.items()
        ):
            cache[key] = {**cache.get(key, {}), **chosen}
            persist()
        slots = chosen["slots"]
        if mode == "normal" and reason == "Офіційний":
            reminder_schedules[key] = slots
        display_updated = chosen["updated"]
        if chosen["source"] == "official":
            display_updated = datetime.fromisoformat(display_updated).strftime("%H:%M")

        schedules.append((day, date, key, chosen, slots, display_updated))

    def process_channel(name, history, sender, persist, dispatch):
        policy = getattr(persist, "policy", None)
        if policy:
            policy.source_expiry.update(emergency=lapka_expiry, start=lapka_expiry, restore=lapka_expiry)
        if not test_mode and (lapka_expiry is None or datetime.now(KYIV).timestamp() <= lapka_expiry):
            print(f"\nАварійний режим: {name}")
            try:
                emergency_sender = sender
                if sender is not None and name == "Telegram":
                    emergency_sender = lambda message: dispatch(send_telegram_emergency,
                        message, token, production_chat
                    )
                check_emergency(operator, history, emergency_sender, persist, group)
            except RuntimeError as error:
                errors.append(f"{name}: {error}")

        for day, date, key, chosen, slots, display_updated in schedules:
            force = mode != "normal"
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
                        schedule_sender = lambda text: dispatch(send_telegram_photo,
                            text, token, chat_id, slots, source=source, dual_preview=dual_preview, now=now,
                            **button_kwargs
                        )
                    else:
                        schedule_sender = lambda text: dispatch(send_telegram,
                            text, token, chat_id, source=source, **button_kwargs
                        )
                elif sender is not None and want_image:
                    if name == "Тестовий Viber":
                        schedule_sender = lambda text: dispatch(send_viber_photo,
                            text, test_viber_token, test_viber_id, slots, images_token,
                            test=True, dual_preview=dual_preview, now=now
                        )
                    elif name == "Viber":
                        schedule_sender = lambda text: dispatch(send_viber_photo,
                            text, viber_token, viber_id, slots, images_token, dual_preview=dual_preview, now=now
                        )
                if test_mode and group != DEFAULT_GROUP:
                    message = "🧪 " + test_label + "\n\n" + message
                if policy:
                    expiries = [official_expiry.get(key)]
                    if chosen["source"] == "lapka":
                        expiries.append(lapka_expiry)
                    if preview is not None:
                        expiries.append(official_expiry.get(tomorrow_key))
                    policy.source_expiry["schedule"] = min((x for x in expiries if x is not None), default=None)
                delivery = []
                if publish(message, schedule_sender, on_result=delivery.append,
                           policy=getattr(persist, "policy", None), history=history,
                           event=f"schedule:{key}", version=slots,
                           until=datetime.combine(date + timedelta(days=1), datetime.min.time(), KYIV).timestamp()):
                    history[key] = slots
                    if not test_mode:
                        # A successful text fallback does not count as a dual image.
                        confirmed_dual = dual_preview if delivery and delivery[0] == Result.SENT_PHOTO else None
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
            if lapka_expiry is not None and datetime.now(KYIV).timestamp() > lapka_expiry:
                print("Нагадування пропущено: знімок Лапки застарів")
            elif operator.get("hasEmergency") is not False:
                print("Нагадування пропущено: аварійний режим або його статус невідомий")
            elif not reminder_schedules:
                print("Нагадування пропущено: офіційний графік не підтверджено")
            else:
                print(f"Канал: {name}")
                checked = datetime.now(KYIV).timestamp()
                fresh = {k: v for k, v in reminder_schedules.items() if checked <= official_expiry.get(k, checked)}
                if policy:
                    for date_key in fresh:
                        expiry = official_expiry.get(date_key)
                        if expiry is not None:
                            policy.source_expiry[date_key] = min(expiry, lapka_expiry or expiry)
                    dates = [policy.source_expiry[k] for k in fresh if k in policy.source_expiry]
                    if dates:
                        policy.source_expiry["midnight"] = min(dates)
                try:
                    check_reminders(fresh, history, sender, persist)
                except (RuntimeError, ValueError) as error:
                    errors.append(f"{name}: нагадування: {error}")

                # Independently check scheduled restoration; failures of the
                # outage-start notice must not prevent this separate reminder.
                restore_sender = sender
                html = sender is not None and name == "Telegram"
                if html:
                    restore_sender = lambda message: dispatch(send_telegram,
                        message, token, production_chat, parse_mode="HTML"
                    )
                try:
                    check_restore_reminders(
                        fresh, history, restore_sender, persist,
                        telegram_html=html
                    )
                except (RuntimeError, ValueError) as error:
                    errors.append(f"{name}: нагадування про увімкнення: {error}")

    if test_mode or dry_run:
        for name, history, sender in channels:
            process_channel(name, history, sender, persist, direct)
    else:
        # Neither controller sees the other platform's mutable working copy.
        # Merge only completed checkpoints, serializing the single atomic file write.
        lock = Lock()
        telegram = deepcopy({k: v for k, v in state.items() if k != "_viber"})
        viber = deepcopy(state.get("_viber", {}))

        results = {}
        policies = {}

        def handle(name, dispatch):
            begin = monotonic()
            try:
                deliver(name, dispatch)
            finally:
                counts = " ".join(f"{key}={value}" for key, value in results.get(name, {}).items())
                print(f"{group} | {name} | {monotonic()-begin:.2f} с | {counts or 'без доставок'}", flush=True)

        def deliver(name, worker):
            def dispatch(*args, **kwargs):
                if write_failed.is_set():
                    raise DeliveryError("Запис стану недоступний", Result.DEFERRED)
                return worker(*args, **kwargs)

            is_tg = name == "Telegram"
            history = telegram if is_tg else viber

            def checkpoint():
                with lock:
                    if is_tg:
                        has_viber = "_viber" in state
                        saved_viber = state.get("_viber")
                        state.clear()
                        state.update(deepcopy(history))
                        if has_viber:
                            state["_viber"] = saved_viber
                    else:
                        state["_viber"] = deepcopy(history)
                    persist()

            policy = Policy(telegram, checkpoint, lambda: datetime.now(KYIV).timestamp(),
                            limit, shared_admin)
            checkpoint.policy = policy
            policy.dispatch = dispatch
            if hasattr(worker, "deadline"):
                worker.deadline = min(worker.deadline, deadline)
            policy.deadline = getattr(worker, "deadline", deadline)
            results[name] = policy.results
            policies[name.lower()] = policy
            if is_tg:
                sender = lambda message: dispatch(send_telegram, message, token, production_chat)
            else:
                sender = lambda message: dispatch(send_viber, message, viber_token, viber_id)
            process_channel(name, history, sender, checkpoint, dispatch)

        if names and monotonic() >= deadline:
            errors.append("Вичерпано бюджет доставок черги")
        elif names:
            run_platforms(names, handle)

        if mode == "normal":
            observations = {name: policy.observation for name, policy in policies.items()}
            if not token:
                observations["telegram"] = "config"
            elif production_chat is None:
                observations["telegram"] = "channel_config"
            if not viber_token or not viber_id:
                observations["viber"] = "channel_config"
            for name, active in enabled.items():
                if not active:
                    observations.pop(name, None)
            for name in blocked:
                observations[name.lower()] = "isolated"

            # Do not delay or spend the budget of a public delivery on private alerts.
            if "Telegram" not in blocked:
                io = AdminIO(deadline)
                try:
                    clock = lambda: datetime.now(KYIV).timestamp()
                    router = Router(state, persist, clock, io, send_admin, limit)
                    router.peer_limits = peer_state.get("_delivery_limits", {})
                    persist.policy = router.policy
                    if shared_admin and observations.get("telegram") in ("token", "rate"):
                        router.unavailable.add("telegram")
                    if monitor_watchdog(state, now, heartbeat_age, monitor_status, persist, group):
                        errors.append("Контроль монітора: службову доставку не підтверджено")
                    if lapka_watchdog(state, now, lapka_error, persist, group):
                        errors.append("Контроль Лапки: службову доставку не підтверджено")
                    cycle = int(os.environ.get("GITHUB_RUN_ID") or clock())
                    if observe(router, group, peer_state, observations,
                               {"telegram": token, "viber": viber_token}, cycle):
                        errors.append("Контроль платформ: службову доставку не підтверджено")
                except StateError:
                    raise
                except Exception as error:
                    errors.append(f"Контроль платформ: {type(error).__name__}")
                finally:
                    io.close()
            monitor_ok = (heartbeat_age is not None and heartbeat_age <= MAX_AGE_SECONDS
                          and all(entry.get("status") not in ("stale", "unknown")
                                  for entry in monitor_status.values()))
            diagnostic(f"{group} | Lapka: {'збій' if lapka_error else 'доступна'} | "
                       f"Монітор: {'актуальний' if monitor_ok else 'немає актуального стану'}",
                       "warning" if lapka_error or not monitor_ok else "notice")
            for name, active in enabled.items():
                if not active:
                    continue
                status = observations.get(name) or "без нових спроб"
                diagnostic(f"{group} | {name}: {status}", "notice" if not observations.get(name)
                           or status == "ok" else "warning")
            if errors:
                diagnostic(f"Група {group}: помилок {len(errors)}. Деталі у журналі запуску.", "error")

    received = len(schedules)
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
