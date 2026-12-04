import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class Conversation(models.Model):
    """Диалог посетителя с менеджером.

    Гость привязан к серверной Django-сессии, поэтому его ID не передаётся
    в браузер и не может быть подменён. Если посетитель авторизован, диалог
    дополнительно связывается с его аккаунтом — это нужно для имени в списке
    оператора.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class Status(models.TextChoices):
        OPEN = "open", "Открыт"
        CLOSED = "closed", "Закрыт"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="chat_conversations",
        verbose_name="Пользователь",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
        verbose_name="Статус",
    )
    visitor_online = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name="Посетитель онлайн",
    )
    visitor_last_seen = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Последняя активность посетителя",
    )
    closed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Закрыт",
    )
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Закрыл",
    )

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "Диалог"
        verbose_name_plural = "Диалоги"
        permissions = [("reply_conversation", "Может отвечать посетителям в чате")]

    def __str__(self):
        return f"Диалог {self.client_label}"

    @property
    def client_label(self):
        if self.user_id and self.user:
            return self.user.get_full_name() or self.user.username
        return f"Гость #{str(self.pk)[:8]}"

    @property
    def is_visitor_online(self):
        """Онлайн, пока по сокету были heartbeat'ы за последние N секунд."""
        if not self.visitor_online or not self.visitor_last_seen:
            return False
        timeout = getattr(settings, "CHAT_PRESENCE_TIMEOUT", 60)
        return self.visitor_last_seen >= timezone.now() - timedelta(
            seconds=timeout
        )


class Message(models.Model):
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="messages"
    )
    client_id = models.UUIDField(default=uuid.uuid4)
    is_staff = models.BooleanField(default=False)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    text = models.TextField(max_length=2000, blank=True)
    image = models.ImageField(upload_to="chat/%Y/%m/", blank=True)
    audio = models.FileField(upload_to="chat/%Y/%m/", blank=True)
    audio_duration = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Сообщение"
        verbose_name_plural = "Сообщения"
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "is_staff", "client_id"],
                name="chat_message_dedup",
            ),
            models.CheckConstraint(
                condition=Q(text__gt="") | ~Q(image="") | ~Q(audio=""),
                name="chat_message_has_content",
            ),
        ]

    def __str__(self):
        if self.text:
            preview = self.text[:40]
        elif self.audio:
            preview = "🎤 Голосовое"
        else:
            preview = "📷 Фото"
        return f"{'Менеджер' if self.is_staff else 'Посетитель'}: {preview}"

    def payload(self):
        return {
            "id": self.pk,
            "client_id": str(self.client_id),
            "is_staff": self.is_staff,
            "text": self.text,
            "image": self.image.url if self.image else "",
            "audio": self.audio.url if self.audio else "",
            "audio_duration": self.audio_duration,
            "created_at": self.created_at.isoformat(),
        }


class PushSubscription(models.Model):
    """Хранит push-подписки браузеров пользователей для отправки уведомлений"""
    objects = models.Manager()

    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, null=True, blank=True,
        related_name="push_subscriptions",
    )
    # Сессия привязывает браузер к текущему посетителю/оператору.
    session_key = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="push_subscriptions",
        db_index=True
    )

    # VAPID endpoint и ключи для push
    endpoint = models.URLField(max_length=500, unique=True)
    auth = models.CharField(max_length=255)
    p256dh = models.CharField(max_length=255)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Push-подписка"
        verbose_name_plural = "Push-подписки"
        ordering = ["-created_at"]

    def __str__(self):
        if self.user:
            user_info = str(self.user)
        elif self.session_key:
            session_short = str(self.session_key)[:8]
            user_info = f"гость {session_short}"
        else:
            user_info = "неизвестный"
        return f"Push-подписка: {user_info}"
