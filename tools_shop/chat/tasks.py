import logging
from datetime import timedelta

from django.db.models import Max, Q
from django.utils import timezone

from .models import Conversation
from .services import (
    broadcast_presence,
    close_conversation,
    expire_stale_presence,
    idle_close_hours,
    presence_timeout,
)

logger = logging.getLogger(__name__)

# Сроки хранения после последнего сообщения.
GUEST_RETENTION_DAYS = 7
REGISTERED_RETENTION_DAYS = 45
EMPTY_RETENTION_HOURS = 12


def cleanup_old_conversations():
    """Удаляет диалоги по срокам, зависящим от статуса клиента.

    Статус вычисляется в момент очистки, а не хранится в диалоге:
    - гость без аккаунта — 7 дней;
    - зарегистрированный клиент — 45 дней;
    - диалог без сообщений — 12 часов.
    """
    now = timezone.now()

    with_messages = Conversation.objects.annotate(
        last_message_at=Max("messages__created_at")
    ).filter(last_message_at__isnull=False)

    guests = with_messages.filter(
        user__isnull=True,
        last_message_at__lt=now - timedelta(days=GUEST_RETENTION_DAYS),
    )
    registered = with_messages.filter(
        user__isnull=False,
        last_message_at__lt=now - timedelta(days=REGISTERED_RETENTION_DAYS),
    )

    deleted = {}
    for name, queryset in (
        ("гости", guests),
        ("клиенты", registered),
    ):
        count = queryset.count()
        if count:
            queryset.delete()
        deleted[name] = count

    empty = Conversation.objects.filter(
        messages__isnull=True,
        created_at__lt=now - timedelta(hours=EMPTY_RETENTION_HOURS),
    )
    empty_count = empty.count()
    if empty_count:
        empty.delete()
    deleted["пустые"] = empty_count

    total = sum(deleted.values())
    if total:
        logger.info(
            "Удалено старых диалогов чата: %s (%s)",
            total,
            ", ".join(f"{name}: {count}" for name, count in deleted.items()),
        )
    else:
        logger.info("Старых диалогов чата для удаления не найдено.")

    return (
        f"Очистка завершена. Удалено диалогов: {total} "
        f"(гости: {deleted['гости']}, "
        f"клиенты: {deleted['клиенты']}, пустые: {deleted['пустые']})"
    )


def sweep_visitor_presence():
    """Переводит в офлайн посетителей без heartbeat и уведомляет операторов."""
    stale = expire_stale_presence()
    for conversation_id, last_seen in stale:
        broadcast_presence(conversation_id, online=False, last_seen=last_seen)

    if stale:
        logger.info("Посетители отмечены офлайн: %s", len(stale))
    return f"Отмечено офлайн: {len(stale)}"


def close_idle_conversations():
    """Закрывает открытые диалоги без сообщений и без посетителя.

    Закрытие не удаляет историю: сроки хранения по-прежнему считает
    cleanup_old_conversations.
    """
    now = timezone.now()
    cutoff = now - timedelta(hours=idle_close_hours())
    presence_cutoff = now - timedelta(seconds=presence_timeout())

    idle = (
        Conversation.objects.filter(status=Conversation.Status.OPEN)
        .annotate(last_message_at=Max("messages__created_at"))
        .filter(last_message_at__lt=cutoff)
        .filter(
            Q(visitor_last_seen__isnull=True)
            | Q(visitor_last_seen__lt=presence_cutoff)
        )
        .select_related("user")
    )

    count = 0
    for conversation in idle:
        if close_conversation(conversation):
            count += 1

    if count:
        logger.info("Закрыто неактивных диалогов чата: %s", count)
    else:
        logger.info("Неактивных диалогов для закрытия не найдено.")
    return f"Закрыто диалогов: {count}"
