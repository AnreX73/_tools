"""Ссылка на веб-почту менеджера для push-уведомлений о заявках."""
from __future__ import annotations

from django.conf import settings

# Веб-интерфейсы почтовых провайдеров для определения адреса по домену.
MAILBOX_URLS = {
    "mail.ru": "https://e.mail.ru/inbox/",
    "list.ru": "https://e.mail.ru/inbox/",
    "bk.ru": "https://e.mail.ru/inbox/",
    "inbox.ru": "https://e.mail.ru/inbox/",
    "internet.ru": "https://e.mail.ru/inbox/",
    "gmail.com": "https://mail.google.com/mail/u/0/#inbox",
    "googlemail.com": "https://mail.google.com/mail/u/0/#inbox",
    "yandex.ru": "https://mail.yandex.ru/",
    "ya.ru": "https://mail.yandex.ru/",
    "yandex.com": "https://mail.yandex.com/",
}


def manager_mailbox_url() -> str:
    """URL веб-почты менеджера.

    Явная настройка ``MANAGER_MAILBOX_URL`` важнее домена получателя.
    """
    explicit = str(getattr(settings, "MANAGER_MAILBOX_URL", "") or "").strip()
    if explicit:
        return explicit
    raw = getattr(settings, "MANAGER_NOTIFY_EMAILS", [])
    if isinstance(raw, str):
        raw = raw.split(",")
    for item in raw:
        address = str(item).strip()
        if "@" not in address:
            continue
        domain = address.rsplit("@", 1)[-1].lower()
        url = MAILBOX_URLS.get(domain)
        if url:
            return url
    return ""
