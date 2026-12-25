"""Manual, fixed samples only. One real test recipient and one simulated outage."""
import os
from time import monotonic, sleep

import bot
from delivery import DeliveryError, Result
from delivery_worker import run_platforms


def configuration(env):
    mode, group = env["RUN_MODE"], env["RUN_GROUP"]
    if (env.get("GITHUB_REF") != "refs/heads/platform-resilience"
            or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or env.get("GITHUB_RUN_ATTEMPT") != "1"
            or env.get("ROUTE_DISTINCT") != "true"
            or mode not in bot.CONTROL_MODES or group not in bot.SUPPORTED_GROUPS):
        raise SystemExit("Недозволений контрольний запуск")
    if mode.startswith("test-viber-"):
        platform = "Viber"
        keys = ["VIBER_TEST_CHANNEL_TOKEN", "VIBER_TEST_SENDER_ID"]
        if mode in ("test-viber-today", "test-viber-dual"):
            keys.append("IMAGES_REPO_TOKEN")
    else:
        platform = "Telegram"
        keys = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_TEST_CHAT_ID"]
        chat = env.get("TELEGRAM_TEST_CHAT_ID", "")
        if not (chat.isascii() and chat.isdecimal() and len(chat) <= 19 and int(chat) > 0):
            raise SystemExit("Потрібен приватний тестовий Telegram")
    credentials = {key: env.get(key, "") for key in keys}
    if any(not value or value.strip() != value for value in credentials.values()):
        raise SystemExit("Неповна тестова конфігурація")
    return platform, mode, group, credentials


def sample(mode, group, credentials):
    # This process serves one sample only. No production destinations or history.
    os.environ.update(credentials)
    try:
        bot.run_group(monotonic(), control_args=["--mode", mode, "--group", group])
    except SystemExit:
        raise DeliveryError("Тестову доставку не підтверджено", Result.UNKNOWN) from None
    return "confirmed"


def outage():
    sleep(2)
    raise DeliveryError("simulated offline", Result.FAILED, block="network")


def main():
    active, mode, group, credentials = configuration(os.environ)
    for key in credentials:
        os.environ.pop(key)
    outcomes = {}

    def handle(name, dispatch):
        if name == active:
            outcomes[name] = dispatch(sample, mode, group, credentials)
        else:
            try:
                dispatch(outage)
            except DeliveryError as error:
                if error.result != Result.FAILED or error.reason != "simulated offline":
                    raise
                outcomes[name] = "simulated offline"
                print(f"{name}: модельована недоступність, без запитів")

    run_platforms(["Telegram", "Viber"], handle)
    if len(outcomes) != 2 or outcomes.get(active) != "confirmed":
        raise SystemExit("Контроль не пройдено")
    print(f"{active}: {mode} підтверджено, ізоляцію перевірено")


if __name__ == "__main__":
    main()
