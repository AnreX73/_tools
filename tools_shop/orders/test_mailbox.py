"""Ссылка из push о заявке в веб-почту менеджера."""
from django.test import TestCase, override_settings
from django.urls import reverse

from .mailbox import manager_mailbox_url


class MailboxTests(TestCase):
    @override_settings(
        MANAGER_MAILBOX_URL="https://mail.example.ru/inbox",
        MANAGER_NOTIFY_EMAILS=["manager@list.ru"],
    )
    def test_explicit_setting_has_priority(self):
        self.assertEqual(manager_mailbox_url(), "https://mail.example.ru/inbox")

    @override_settings(MANAGER_MAILBOX_URL="", MANAGER_NOTIFY_EMAILS=["manager@list.ru"])
    def test_list_ru_uses_mail_ru(self):
        self.assertEqual(manager_mailbox_url(), "https://e.mail.ru/inbox/")

    @override_settings(MANAGER_MAILBOX_URL="", MANAGER_NOTIFY_EMAILS=["sales@gmail.com"])
    def test_gmail_uses_google_mail(self):
        self.assertEqual(
            manager_mailbox_url(), "https://mail.google.com/mail/u/0/#inbox"
        )

    @override_settings(MANAGER_MAILBOX_URL="", MANAGER_NOTIFY_EMAILS=["boss@ya.ru"])
    def test_yandex_uses_yandex_mail(self):
        self.assertEqual(manager_mailbox_url(), "https://mail.yandex.ru/")

    @override_settings(MANAGER_MAILBOX_URL="", MANAGER_NOTIFY_EMAILS=["x@example.com"])
    def test_unknown_domain_has_no_mailbox(self):
        self.assertEqual(manager_mailbox_url(), "")

    @override_settings(MANAGER_MAILBOX_URL="https://e.mail.ru/inbox/")
    def test_mailbox_endpoint_redirects_to_webmail(self):
        response = self.client.get(reverse("orders:mailbox"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://e.mail.ru/inbox/")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertIn("noindex", response["X-Robots-Tag"])

    @override_settings(MANAGER_MAILBOX_URL="", MANAGER_NOTIFY_EMAILS=[])
    def test_mailbox_endpoint_is_404_without_url(self):
        response = self.client.get(reverse("orders:mailbox"))
        self.assertEqual(response.status_code, 404)
