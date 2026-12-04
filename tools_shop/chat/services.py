import time
from datetime import timedelta

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import Conversation, Message

OPERATORS_GROUP = "chat.operators"
RATE_LIMIT_PER_MINUTE = 20

CLIENT_STATUS_LABELS = {
    "guest": "Гость",
    "registered": "Клиент",
}


class ChatError(Exception):
    """Ошибка, которую можно показать посетителю."""


class RateLimited(ChatError):
    """Слишком много сообщений за минуту."""


def can_reply(user):
    """Отвечать в чате могут сотрудники с правом chat.reply_conversation."""
    return bool(
        user
        and user.is_authenticated
        and user.is_staff
        and user.has_perm("chat.reply_conversation")
    )


# ── Присутствие посетителя ─────────────────────────────────────────────────

def presence_timeout():
    """Сколько секунд без heartbeat считаем посетителя офлайн."""
    return int(getattr(settings, "CHAT_PRESENCE_TIMEOUT", 60))


def idle_close_hours():
    """Через сколько часов без активности диалог закрывается автоматически."""
    return int(getattr(settings, "CHAT_IDLE_CLOSE_HOURS", 24))


def _presence_write_allowed(conversation):
    """Не пишем last_seen в БД на каждый ping: не чаще раза в N секунд."""
    throttle = max(5, presence_timeout() // 3)
    try:
        return cache.add(
            f"chat:presence-write:{conversation.pk}",
            1,
            timeout=throttle,
        )
    except Exception:
        # Ошибка кэша не должна ломать чат: просто пишем в БД.
        return True


def conversation_presence(conversation):
    """JSON-безопасное состояние присутствия для WS и снапшота."""
    return {
        "conversation_id": str(conversation.pk),
        "visitor_online": conversation.is_visitor_online,
        "visitor_last_seen": (
            conversation.visitor_last_seen.isoformat()
            if conversation.visitor_last_seen
            else None
        ),
    }


def conversation_state(conversation):
    """Присутствие + статус диалога для history и событий."""
    state = conversation_presence(conversation)
    state.update(
        {
            "id": str(conversation.pk),
            "status": conversation.status,
            "status_label": conversation.get_status_display(),
            "closed_at": (
                conversation.closed_at.isoformat()
                if conversation.closed_at
                else None
            ),
        }
    )
    return state


def broadcast_presence(conversation_id, *, online, last_seen):
    """Presence получают только операторские сокеты.

    Сокет посетителя в группу операторов не входит, поэтому его поток
    сообщений остаётся чистым (history, message, conversation).
    """
    from channels.layers import get_channel_layer

    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    payload = {
        "conversation_id": str(conversation_id),
        "visitor_online": bool(online),
        "visitor_last_seen": last_seen.isoformat() if last_seen else None,
    }
    async_to_sync(channel_layer.group_send)(
        OPERATORS_GROUP,
        {"type": "presence.update", "presence": payload},
    )


def touch_visitor(conversation, *, online=False, force=False, broadcast=False):
    """Обновляет last_seen, а при online=True поднимает флаг присутствия.

    Возвращает True, если посетитель перешёл из офлайна в онлайн.
    """
    now = timezone.now()
    if not force and not _presence_write_allowed(conversation):
        return False

    changed = False
    if online:
        changed = bool(
            Conversation.objects.filter(
                pk=conversation.pk, visitor_online=False
            ).update(visitor_online=True, visitor_last_seen=now)
        )
        if not changed:
            Conversation.objects.filter(pk=conversation.pk).update(
                visitor_last_seen=now
            )
        conversation.visitor_online = True
    else:
        Conversation.objects.filter(pk=conversation.pk).update(
            visitor_last_seen=now
        )

    conversation.visitor_last_seen = now
    if changed and broadcast:
        broadcast_presence(conversation.pk, online=True, last_seen=now)
    return changed


def expire_stale_presence(now=None):
    """Переводит в офлайн тех, от кого давно не было heartbeat.

    Возвращает список (conversation_id, last_seen) для рассылки события.
    """
    now = now or timezone.now()
    cutoff = now - timedelta(seconds=presence_timeout())
    stale = Conversation.objects.filter(visitor_online=True).filter(
        Q(visitor_last_seen__isnull=True) | Q(visitor_last_seen__lt=cutoff)
    )
    rows = list(stale.values_list("pk", "visitor_last_seen"))
    if not rows:
        return []

    pks = [pk for pk, _ in rows]
    Conversation.objects.filter(pk__in=pks, visitor_online=True).filter(
        Q(visitor_last_seen__isnull=True) | Q(visitor_last_seen__lt=cutoff)
    ).update(visitor_online=False)

    offline = set(
        Conversation.objects.filter(
            pk__in=pks, visitor_online=False
        ).values_list("pk", flat=True)
    )
    return [(pk, last_seen) for pk, last_seen in rows if pk in offline]


def broadcast_conversation(conversation):
    """Смена статуса диалога: в тред и в список операторов."""
    from channels.layers import get_channel_layer

    channel_layer = get_channel_layer()
    if channel_layer is None:
        return

    async_to_sync(channel_layer.group_send)(
        f"chat.{conversation.pk.hex}",
        {
            "type": "chat.conversation",
            "conversation": conversation_state(conversation),
        },
    )

    last = conversation.messages.order_by("-id").first()
    if last:
        async_to_sync(channel_layer.group_send)(
            OPERATORS_GROUP,
            {
                "type": "inbox.update",
                "conversation": summary(conversation, last),
            },
        )


def close_conversation(conversation, *, user=None, broadcast=True):
    """Закрывает диалог. Закрытие мягкое: посетитель может вернуть его."""
    if conversation.status == Conversation.Status.CLOSED:
        return False

    now = timezone.now()
    Conversation.objects.filter(pk=conversation.pk).update(
        status=Conversation.Status.CLOSED,
        closed_at=now,
        closed_by=user,
    )
    conversation.status = Conversation.Status.CLOSED
    conversation.closed_at = now
    conversation.closed_by = user
    if broadcast:
        broadcast_conversation(conversation)
    return True


def reopen_conversation(conversation, *, broadcast=True):
    """Возвращает закрытый диалог в работу, сохраняя историю."""
    if conversation.status == Conversation.Status.OPEN:
        return False

    Conversation.objects.filter(pk=conversation.pk).update(
        status=Conversation.Status.OPEN,
        closed_at=None,
        closed_by=None,
    )
    conversation.status = Conversation.Status.OPEN
    conversation.closed_at = None
    conversation.closed_by = None
    if broadcast:
        broadcast_conversation(conversation)
    return True


def client_status(conversation):
    """Статус клиента: гость или авторизованный клиент.

    В этом проекте корзина хранится в сессии, а не в отдельной модели,
    поэтому статус «С корзиной» не вычисляется и не хранится.
    """
    return "registered" if conversation.user_id else "guest"


def summary(conversation, message):
    """Краткая сводка диалога для списка в виджете оператора."""
    status = client_status(conversation)
    return {
        "id": str(conversation.pk),
        "client_label": conversation.client_label,
        "client_status": status,
        "client_status_label": CLIENT_STATUS_LABELS[status],
        "status": conversation.status,
        "status_label": conversation.get_status_display(),
        "visitor_online": conversation.is_visitor_online,
        "visitor_last_seen": (
            conversation.visitor_last_seen.isoformat()
            if conversation.visitor_last_seen
            else None
        ),
        "updated_at": message.created_at.isoformat(),
        "last_text": message_preview(message),
        "last_is_staff": message.is_staff,
        "has_image": bool(message.image),
        "has_audio": bool(message.audio),
    }


def message_preview(message, limit=80):
    """Текст для списка диалогов, push и админки."""
    if message.text:
        return message.text[:limit]
    if message.audio:
        return "🎤 Голосовое сообщение"
    return "📷 Фото"


def _check_rate_limit(conversation, is_staff):
    # Общий счётчик в Redis ограничивает все вкладки одной стороны диалога.
    key = (
        f"chat-rate:{conversation.pk}:{int(is_staff)}:"
        f"{int(time.time()) // 60}"
    )
    cache.add(key, 0, timeout=120)
    if cache.incr(key) > RATE_LIMIT_PER_MINUTE:
        raise RateLimited("Слишком много сообщений. Подождите минуту.")


def create_message(
    conversation,
    *,
    is_staff,
    client_id,
    text="",
    image=None,
    audio=None,
    audio_duration=0,
    author=None,
):
    """Создаёт сообщение с защитой от повторной отправки.

    Возвращает пару (message, created). Если сообщение с таким client_id
    уже есть, возвращает существующее и created=False.
    """
    text = (text or "").strip()
    if not text and not image and not audio:
        raise ChatError("Введите сообщение, прикрепите фото или голосовое.")
    if len(text) > 2000:
        raise ChatError("Введите сообщение до 2000 символов.")

    existing = Message.objects.filter(
        conversation=conversation,
        is_staff=is_staff,
        client_id=client_id,
    ).first()
    if existing:
        return existing, False

    if is_staff and conversation.status == Conversation.Status.CLOSED:
        raise ChatError("Диалог закрыт. Откройте его снова, чтобы ответить.")

    _check_rate_limit(conversation, is_staff)

    # Посетитель вернулся в закрытый диалог — продолжаем ту же переписку.
    # Событие о смене статуса уйдёт вместе с сообщением (conversation_status).
    if not is_staff and conversation.status == Conversation.Status.CLOSED:
        reopen_conversation(conversation, broadcast=False)

    try:
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation,
                is_staff=is_staff,
                client_id=client_id,
                text=text,
                image=image,
                audio=audio,
                audio_duration=audio_duration,
                author=author if is_staff else None,
            )
            Conversation.objects.filter(pk=conversation.pk).update(
                updated_at=timezone.now()
            )
    except IntegrityError:
        # Параллельная отправка того же client_id: возвращаем уже созданное.
        existing = Message.objects.filter(
            conversation=conversation,
            is_staff=is_staff,
            client_id=client_id,
        ).first()
        if existing:
            return existing, False
        raise
    return message, True


def broadcast_message(conversation, message, *, created):
    """Отправляет сообщение в WebSocket-группу диалога и операторам."""
    from channels.layers import get_channel_layer

    channel_layer = get_channel_layer()
    if channel_layer is None:
        return

    async_to_sync(channel_layer.group_send)(
        f"chat.{conversation.pk.hex}",
        {
            "type": "chat.message",
            "message": message.payload(),
            "conversation_status": conversation.status,
        },
    )
    if created:
        async_to_sync(channel_layer.group_send)(
            OPERATORS_GROUP,
            {
                "type": "inbox.update",
                "conversation": summary(conversation, message),
            },
        )


def notify_push(conversation, message):
    """Push-уведомления о новом сообщении через существующий chat.push."""
    from .push import enqueue_message_push

    enqueue_message_push(message.pk)


def publish_message(conversation, message, *, created):
    broadcast_message(conversation, message, created=created)
    if created:
        notify_push(conversation, message)
