"""Web Push delivery runs in the existing Django Q worker."""
import json
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.urls import reverse
from django.utils import timezone
from django_q.tasks import async_task
from pywebpush import WebPushException, webpush

from .models import Message, PushSubscription
from .services import message_preview

logger = logging.getLogger(__name__)


def configured():
    return bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY and settings.VAPID_SUBJECT)


def enqueue_message_push(message_id):
    if not configured():
        return
    try:
        async_task("chat.push.send_message_push", message_id)
    except Exception:
        logger.exception("Could not enqueue chat push")


def _session_data(subscription):
    session = Session.objects.filter(
        session_key=subscription.session_key,
        expire_date__gt=timezone.now(),
    ).first()
    return session.get_decoded() if session else {}


def _staff_session_valid(subscription):
    return _session_data(subscription).get("_auth_user_id") == str(subscription.user_id)


def _deliver(subscription, payload):
    try:
        webpush(
            subscription_info={"endpoint": subscription.endpoint,
                               "keys": {"auth": subscription.auth, "p256dh": subscription.p256dh}},
            data=payload, vapid_private_key=settings.VAPID_PRIVATE_KEY,
            vapid_claims={"sub": settings.VAPID_SUBJECT}, timeout=10, ttl=3600,
        )
    except WebPushException as exc:
        if exc.response is not None and exc.response.status_code in (404, 410):
            subscription.delete()
        else:
            logger.warning("Push delivery failed for subscription %s", subscription.pk)
    except Exception:
        logger.warning("Push delivery failed for subscription %s", subscription.pk)


def send_message_push(message_id):
    message = Message.objects.filter(pk=message_id).first()
    if message is None or not configured():
        return
    if message.is_staff:
        subscriptions = PushSubscription.objects.filter(conversation_id=message.conversation_id)
        url = "/?chat=open"
    else:
        users = get_user_model().objects.filter(is_active=True, is_staff=True)
        operator_ids = [user.pk for user in users if user.has_perm("chat.reply_conversation")]
        subscriptions = PushSubscription.objects.filter(user_id__in=operator_ids, conversation__isnull=True)
        url = f"/chat/operator/{message.conversation_id}/"
    payload = json.dumps({
        "title": "Ответ оператора" if message.is_staff else "Новое сообщение посетителя",
        "body": message_preview(message, limit=160),
        "tag": f"chat-{message.conversation_id}",
        "data": {"url": url},
    }, ensure_ascii=False)
    for subscription in subscriptions.iterator():
        if message.is_staff:
            valid = _session_data(subscription).get("chat_conversation") == str(message.conversation_id)
        else:
            valid = _staff_session_valid(subscription)
        if not valid:
            subscription.delete()
            continue
        _deliver(subscription, payload)


def send_order_push(order_id):
    """Push сотрудникам о новой заявке; клик ведёт в почту менеджера."""
    if not configured():
        return
    from orders.mailbox import manager_mailbox_url
    from orders.models import Order

    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        return
    staff_ids = list(
        get_user_model().objects.filter(is_active=True, is_staff=True)
        .values_list("pk", flat=True)
    )
    if not staff_ids:
        return
    if manager_mailbox_url():
        url = reverse("orders:mailbox")
    else:
        url = reverse("admin:orders_order_change", args=[order.pk])
    contact = order.contact_name or order.contact_email
    payload = json.dumps({
        "title": f"Новая заявка № {order.number}",
        "body": f"{contact} · {order.items_total:.2f} ₽",
        "tag": f"order-{order.pk}",
        "data": {"url": url},
    }, ensure_ascii=False)
    subscriptions = PushSubscription.objects.filter(
        user_id__in=staff_ids, conversation__isnull=True,
    )
    for subscription in subscriptions.iterator():
        if not _staff_session_valid(subscription):
            subscription.delete()
            continue
        _deliver(subscription, payload)
