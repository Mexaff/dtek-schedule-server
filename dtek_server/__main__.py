"""python -m dtek_server [--host 127.0.0.1] [--port 8080] [--browser auto|edge|chromium] [--url URL]

Every option can also come from an environment variable (handy in Docker): DTEK_HOST, DTEK_PORT,
DTEK_BROWSER, DTEK_URL, DTEK_PAGE_TTL, DTEK_DB, DTEK_POLL_INTERVAL, DTEK_MAX_SUBSCRIPTIONS; secrets only from
the environment: DTEK_FCM_CREDENTIALS (path to the Firebase service-account JSON), DTEK_TELEGRAM_TOKEN_FILE
(path to a file with the Telegram bot token, for "tg:" subscriptions made by the bot); DTEK_BOT_HOOK
(host:port of the bot: it is told about every message sent to its chats); DTEK_PROXY_FILE (path to a file with
one line host:port:user:pass: an HTTP proxy for the DTEK browser only)."""

import argparse
import os
import sys

from .app import MAX_SUBSCRIPTIONS, serve
from .push import TELEGRAM_VERSION, Fcm, LogSender, Router, Store, TelegramSender
from .site import DEFAULT_URL, Site


def main(argv=None):
    env = os.environ.get
    p = argparse.ArgumentParser(prog="dtek_server", description="HTTP API: графік відключень ДТЕК за адресою.")
    p.add_argument("--host", default=env("DTEK_HOST", "127.0.0.1"),
                   help="127.0.0.1 — тільки цей комп'ютер (і Caddy на ньому); 0.0.0.0 — доступ з мережі напряму")
    p.add_argument("--port", type=int, default=int(env("DTEK_PORT", "8080")))
    p.add_argument("--browser", choices=["auto", "edge", "chromium"], default=env("DTEK_BROWSER", "auto"))
    p.add_argument("--url", default=env("DTEK_URL", DEFAULT_URL), help="сторінка shutdowns потрібного ДТЕК")
    p.add_argument("--page-ttl", type=int, default=int(env("DTEK_PAGE_TTL", "300")),
                   help="як часто перезавантажувати сторінку з графіком, секунд")
    p.add_argument("--db", default=env("DTEK_DB", "subscriptions.db"), help="файл SQLite з підписками на push")
    p.add_argument("--poll-interval", type=int, default=int(env("DTEK_POLL_INTERVAL", "300")),
                   help="як часто перевіряти зміни для підписок, секунд")
    p.add_argument("--stats", action="store_true", help="показати, скільки підписок з якої версії застосунку, і вийти")
    p.add_argument("--max-subscriptions", type=int, default=int(env("DTEK_MAX_SUBSCRIPTIONS", str(MAX_SUBSCRIPTIONS))),
                   help="скільки всього підписок на push приймати")
    args = p.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    if args.stats:
        return print(version_report(Store(args.db).versions()))

    fcm_file, tg_file = env("DTEK_FCM_CREDENTIALS"), env("DTEK_TELEGRAM_TOKEN_FILE")
    if not fcm_file:
        print("Увага: DTEK_FCM_CREDENTIALS не задано — push не надсилаються, лише пишуться в лог.", flush=True)
    if not tg_file:
        print("Увага: DTEK_TELEGRAM_TOKEN_FILE не задано — повідомлення в Telegram лише пишуться в лог.", flush=True)
    store = Store(args.db)
    sender = Router(Fcm(fcm_file) if fcm_file else LogSender(),
                    TelegramSender(tg_file, store, env("DTEK_BOT_HOOK")) if tg_file else LogSender())
    serve(Site(args.url, args.browser, page_ttl=max(args.page_ttl, 60), proxy_file=env("DTEK_PROXY_FILE")),
          args.host, args.port,
          store, sender, max(args.poll_interval, 60), args.max_subscriptions)


FIRST_HTTPS_VERSION = 9  # 1.8: the first app version on HTTPS; it re-subscribes itself after the update


def version_report(counts):
    """{version or None: count} → text: subscriptions per app version and «оновились N з M»."""
    def label(v):
        if v is None:
            return "до 1.8 (підписка ще зі старої версії)"
        return f"versionCode {v}" if v.isdigit() else v

    counts = dict(counts)
    telegram = counts.pop(TELEGRAM_VERSION, 0)  # bot chats are not phones: kept out of «оновились»
    updated = sum(n for v, n in counts.items() if v and v.isdigit() and int(v) >= FIRST_HTTPS_VERSION)
    lines = [f"{label(v)}: {n}" for v, n in sorted(counts.items(), key=lambda kv: (kv[0] is None, kv[0] or ""))]
    return "\n".join(lines + [f"Telegram: {telegram}", f"оновились до 1.8+: {updated} з {sum(counts.values())}"])


if __name__ == "__main__":
    main()
