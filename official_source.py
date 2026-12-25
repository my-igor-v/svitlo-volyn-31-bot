import requests

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
OFFICIAL_URL = (
    "https://raw.githubusercontent.com/"
    "my-igor-v/volyn-energy-monitor/"
    "main/archive/health.json"
)
DEFAULT_GROUP = "3.1"
SUPPORTED_GROUPS = (DEFAULT_GROUP, "5.1")


def official_url(group):
    if group not in SUPPORTED_GROUPS:
        raise ValueError("Невідома група")
    if group == DEFAULT_GROUP:
        return OFFICIAL_URL
    return OFFICIAL_URL.replace("/archive/health.json", f"/archive/groups/{group}/health.json")


MAX_AGE_SECONDS = 10 * 60
CLOCK_SKEW_SECONDS = 30


def parse_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Відсутній час перевірки")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Час перевірки без часового поясу")
    return result.astimezone(KYIV)


def age_seconds(value, now):
    age = (now - parse_timestamp(value)).total_seconds()
    if age < -CLOCK_SKEW_SECONDS:
        raise ValueError("Час перевірки в майбутньому")
    return max(0, age)


def normalize_schedule(item, date, now, group=DEFAULT_GROUP):
    if not isinstance(item, dict) or item.get("date") != date or item.get("queue") != group:
        raise ValueError("Некоректна дата або група")
    slots = item.get("slots")
    if not isinstance(slots, list) or len(slots) != 48:
        raise ValueError("Некоректна кількість комірок")
    if any(type(slot) is not int or slot not in (0, 1) for slot in slots):
        raise ValueError("Некоректний формат комірок")
    if type(item.get("off_minutes")) is not int or item["off_minutes"] != sum(slots) * 30:
        raise ValueError("Некоректна тривалість відключення")
    raw_updated = item.get("updated")
    if not isinstance(raw_updated, str):
        raise ValueError("Відсутній час оновлення")
    updated = datetime.fromisoformat(raw_updated)
    updated = updated.replace(tzinfo=KYIV) if updated.tzinfo is None else updated.astimezone(KYIV)
    if updated > now + timedelta(seconds=CLOCK_SKEW_SECONDS):
        raise ValueError("Час оновлення в майбутньому")
    return {
        "date": date, "slots": slots, "updated": updated.isoformat(),
        "off_minutes": sum(slots) * 30, "source": "official"
    }


def parse_health(payload, now, group=DEFAULT_GROUP):
    if group not in SUPPORTED_GROUPS:
        raise ValueError("Невідома група")
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("Некоректна версія health.json")
    days = payload.get("days")
    if not isinstance(days, dict):
        raise ValueError("Некоректна структура health.json")
    heartbeat_age = age_seconds(payload.get("checked_at"), now)
    official, statuses = {}, {}
    for offset in (0, 1):
        date = (now.date() + timedelta(days=offset)).isoformat()
        item = days.get(date)
        statuses[date] = {
            "status": "unknown", "previously_available": True
        }
        if not isinstance(item, dict):
            print(f"Монітор {date}: немає результату перевірки")
            continue
        try:
            age = age_seconds(item.get("checked_at"), now)
            status = item.get("status")
            if status not in ("verified", "absent", "error"):
                raise ValueError("Невідомий статус перевірки")
            if age > MAX_AGE_SECONDS or heartbeat_age > MAX_AGE_SECONDS:
                status = "stale"
            previous = item.get("previously_available")
            if type(previous) is not bool:
                # Якщо історія не підтверджена, не дозволяємо резервну заміну.
                previous = True
            if status == "verified":
                official[date] = normalize_schedule(item.get("schedule"), date, now, group)
                previous = True
            statuses[date] = {
                "status": status,
                "previously_available": previous,
                "age_seconds": age,  # Preserve precision for the pre-delivery freshness check.
            }
            print(f"Монітор {date}: {status}; вік перевірки {round(age)} сек")
        except (ValueError, TypeError, OverflowError) as error:
            print(f"Монітор {date}: некоректні дані: {error}")
    return official, statuses, heartbeat_age


def get_official_monitor(now=None, group=DEFAULT_GROUP):
    now = now or datetime.now(KYIV)
    response = requests.get(
        official_url(group),
        params={"t": int(now.timestamp())},
        headers={"Accept": "application/json", "Cache-Control": "no-cache"},
        timeout=15,
        allow_redirects=False
    )
    if response.status_code != 200:
        raise RuntimeError(f"Монітор GitHub HTTP {response.status_code}")
    return parse_health(response.json(), now, group)


def get_official_schedules(now=None, group=DEFAULT_GROUP):
    schedules, _, _ = get_official_monitor(now, group)
    return schedules


if __name__ == "__main__":
    import json
    print(json.dumps(get_official_schedules(), ensure_ascii=False, indent=2))
