"""
orders/pdf.py

Формирование PDF счёта из HTML-шаблона через WeasyPrint.

Почему отдельный модуль:
* шаблон и рендер не зависят от django-q2 и админки;
* в тестах можно подменить ``_html_class`` и не требовать системных
  библиотек Pango/GTK;
* при отсутствии WeasyPrint ошибка понятная, а задача django-q2 получает
  исключение и уходит на повтор.

Все данные покупателя подставляются в шаблон обычными ``{{ ... }}``:
Django экранирует их, поэтому ``|safe`` здесь не нужен и запрещён.
"""
from __future__ import annotations

from django.conf import settings
from django.template.loader import render_to_string

from companies.models import LegalEntity
from companies.seller import get_seller, is_seller_configured

from .models import Invoice, Order


class InvoicePDFError(Exception):
    """PDF счёта сформировать не удалось."""


class OrderPDFError(Exception):
    """PDF заявки сформировать не удалось."""


def _html_class():
    """
    Ленивый импорт WeasyPrint.

    На Windows без GTK3/Pango импорт падает с OSError; приложение не должно
    падать целиком из-за этого — ошибка возникнет только при генерации PDF.
    """
    from weasyprint import HTML

    return HTML


def _legal_form_label(value: str) -> str:
    return dict(LegalEntity.LegalForm.choices).get(str(value or ""), str(value or ""))


def _write_pdf(html: str, error_cls, error_message: str) -> bytes:
    """Рендер HTML в PDF; ошибки WeasyPrint/системных библиотек — в понятную."""
    try:
        html_class = _html_class()
        return html_class(
            string=html,
            base_url=str(settings.BASE_DIR),
        ).write_pdf()
    except Exception as exc:  # noqa: BLE001 - наружу нужна понятная ошибка
        raise error_cls(error_message) from exc


def _buyer_requisites(order: Order) -> dict[str, str]:
    """
    Реквизиты покупателя для документов по заявке.

    Снимок заявки важнее карточки организации: в нём то, что покупатель указал
    при оформлении. Если в снимке поля нет, подставляем значение из карточки.
    """
    snapshot = order.requisites_snapshot or {}
    company = order.company
    return {
        "short_name": str(snapshot.get("short_name") or company.short_name or ""),
        "full_name": str(snapshot.get("full_name") or company.full_name or ""),
        "legal_form": str(snapshot.get("legal_form") or company.legal_form or ""),
        "inn": str(snapshot.get("inn") or company.inn or ""),
        "kpp": str(snapshot.get("kpp") or company.kpp or ""),
        "ogrn": str(company.ogrn or ""),
        "legal_address": str(
            snapshot.get("legal_address") or company.legal_address or ""
        ),
        "bank_name": str(snapshot.get("bank_name") or company.bank_name or ""),
        "bik": str(snapshot.get("bik") or company.bik or ""),
        "correspondent_account": str(
            snapshot.get("correspondent_account")
            or company.correspondent_account
            or ""
        ),
        "checking_account": str(
            snapshot.get("checking_account") or company.checking_account or ""
        ),
    }


def render_order_pdf(order: Order) -> bytes:
    """
    Возвращает PDF заявки как bytes.

    Заявка — внутренний документ для менеджера: реквизиты и контакты
    покупателя, доставка, состав и итог. Статусы, счёт и оплата в него не
    попадают. Шапка продавца выводится, только если профиль заполнен:
    отсутствие реквизитов продавца не мешает выгрузить заявку.
    """
    seller = get_seller()
    buyer = _buyer_requisites(order)

    html = render_to_string(
        "orders/order_pdf.html",
        {
            "order": order,
            "seller": seller,
            "seller_configured": is_seller_configured(seller),
            "buyer": buyer,
            "buyer_legal_form": _legal_form_label(buyer["legal_form"]),
        },
    )
    return _write_pdf(
        html,
        OrderPDFError,
        "Не удалось сформировать PDF заявки. Проверьте установку "
        "WeasyPrint и системных библиотек Pango/GTK.",
    )


def render_invoice_pdf(invoice: Invoice) -> bytes:
    """
    Возвращает PDF счёта как bytes.

    Реквизиты продавца берутся из снимка счёта (``Invoice.seller_snapshot``).
    Для старых счетов без снимка — из активного профиля продавца. Реквизиты
    покупателя — из снимка заявки, а не из текущей карточки организации:
    счёт должен соответствовать тому, что покупатель указал при оформлении.
    """
    seller = invoice.seller_snapshot or get_seller()
    if not is_seller_configured(seller):
        raise InvoicePDFError(
            "Реквизиты продавца не заполнены. Откройте «Реквизиты продавца» "
            "в админке и укажите наименование, ИНН и юридический адрес."
        )
    order = invoice.order
    buyer = order.requisites_snapshot or {}

    html = render_to_string(
        "orders/invoice_pdf.html",
        {
            "invoice": invoice,
            "order": order,
            "seller": seller,
            "buyer": buyer,
            "buyer_legal_form": _legal_form_label(
                str(buyer.get("legal_form", ""))
            ),
        },
    )

    return _write_pdf(
        html,
        InvoicePDFError,
        "Не удалось сформировать PDF счёта. Проверьте установку "
        "WeasyPrint и системных библиотек Pango/GTK.",
    )
