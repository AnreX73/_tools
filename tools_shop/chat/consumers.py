import uuid

from asgiref.sync import async_to_sync
from channels.generic.websocket import JsonWebsocketConsumer
from django.core.exceptions import ValidationError
from django.utils import timezone

from .models import Conversation
from .services import (
    OPERATORS_GROUP,
    ChatError,
    RateLimited,
    broadcast_presence,
    can_reply,
    conversation_state,
    create_message,
    expire_stale_presence,
    publish_message,
    summary,
    touch_visitor,
)


class ChatConsumer(JsonWebsocketConsumer):
    def connect(self):
        self.group_name = None
        self.joined_operators = False
        self.conversation = None
        route = self.scope.get("url_route", {}).get("kwargs", {})
        self.operator = "pk" in route
        user = self.scope.get("user")

        if self.operator:
            if not can_reply(user):
                self.close(code=4403)
                return
            conversation_id = route["pk"]
        else:
            session = self.scope.get("session")
            conversation_id = session.get("chat_conversation") if session else None

        if conversation_id:
            try:
                self.conversation = (
                    Conversation.objects.select_related("user")
                    .filter(pk=conversation_id)
                    .first()
                )
            except (ValidationError, ValueError):
                self.conversation = None

        if self.conversation is None:
            self.close(code=4403)
            return

        self.group_name = f"chat.{self.conversation.pk.hex}"
        # Подписываемся до accept: сообщения, отправленные параллельно,
        # браузер отсеет по ID.
        async_to_sync(self.channel_layer.group_add)(
            self.group_name, self.channel_name
        )
        if self.operator:
            # Тред оператора тоже слушает presence и обновления инбокса.
            async_to_sync(self.channel_layer.group_add)(
                OPERATORS_GROUP, self.channel_name
            )
            self.joined_operators = True
        self.accept()

        changed = False
        if not self.operator:
            changed = touch_visitor(
                self.conversation,
                online=True,
                force=True,
                broadcast=False,
            )

        messages = list(self.conversation.messages.order_by("-id")[:100])
        self.send_json(
            {
                "type": "history",
                "messages": [m.payload() for m in reversed(messages)],
                "conversation": conversation_state(self.conversation),
            }
        )

        if changed:
            broadcast_presence(
                self.conversation.pk,
                online=True,
                last_seen=self.conversation.visitor_last_seen,
            )

    def disconnect(self, code):
        if not self.operator and self.conversation is not None:
            # Не объявляем офлайн сразу: sweep подождёт heartbeat-таймаут.
            touch_visitor(self.conversation, online=False, force=True)
        if self.joined_operators:
            async_to_sync(self.channel_layer.group_discard)(
                OPERATORS_GROUP, self.channel_name
            )
        if self.group_name:
            async_to_sync(self.channel_layer.group_discard)(
                self.group_name, self.channel_name
            )

    def receive(self, text_data=None, bytes_data=None, **kwargs):
        if (
            bytes_data is not None
            or text_data is None
            or len(text_data.encode("utf-8")) > 16384
        ):
            self.close(code=1009)
            return
        try:
            content = self.decode_json(text_data)
        except (ValueError, TypeError):
            self.send_json(
                {"type": "error", "message": "Некорректный формат сообщения."}
            )
            return
        self.receive_json(content)

    def receive_json(self, content, **kwargs):
        if not isinstance(content, dict):
            self.send_json(
                {"type": "error", "message": "Некорректный формат сообщения."}
            )
            return

        if content.get("type") == "ping":
            if not self.operator:
                touch_visitor(
                    self.conversation,
                    online=True,
                    broadcast=True,
                )
            self.send_json(
                {"type": "pong", "server_time": timezone.now().isoformat()}
            )
            return

        try:
            client_id = uuid.UUID(str(content.get("client_id")))
        except (ValueError, TypeError):
            self.send_json(
                {"type": "error", "message": "Некорректный идентификатор сообщения."}
            )
            return

        text = content.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            self.send_json(
                {"type": "error", "message": "Введите сообщение от 1 до 2000 символов."}
            )
            return

        user = self.scope.get("user")
        if self.operator and not can_reply(user):
            self.close(code=4403)
            return

        try:
            message, created = create_message(
                self.conversation,
                is_staff=self.operator,
                author=user if self.operator else None,
                text=text,
                client_id=client_id,
            )
        except RateLimited as exc:
            self.send_json({"type": "error", "message": str(exc)})
            return
        except ChatError as exc:
            self.send_json({"type": "error", "message": str(exc)})
            return

        if created:
            publish_message(self.conversation, message, created=True)
        else:
            self.send_json({"type": "message", "message": message.payload()})

    def chat_message(self, event):
        payload = {"type": "message", "message": event["message"]}
        if "conversation_status" in event:
            payload["conversation_status"] = event["conversation_status"]
        self.send_json(payload)

    def chat_conversation(self, event):
        self.send_json(
            {"type": "conversation", "conversation": event["conversation"]}
        )

    def presence_update(self, event):
        # OPERATORS_GROUP общий, поэтому тред берёт только свой диалог.
        presence = event.get("presence") or {}
        if presence.get("conversation_id") != str(self.conversation.pk):
            return
        self.send_json({"type": "presence", "presence": presence})

    def inbox_update(self, event):
        # Тред не ведёт список диалогов; снапшот и обновления — у инбокса.
        pass


class OperatorInboxConsumer(JsonWebsocketConsumer):
    """Список диалогов для виджета оператора: снимок и живые обновления."""

    def connect(self):
        self.joined = False
        if not can_reply(self.scope.get("user")):
            self.close(code=4403)
            return
        async_to_sync(self.channel_layer.group_add)(
            OPERATORS_GROUP, self.channel_name
        )
        self.joined = True
        self.accept()
        self.send_json({"type": "inbox", "conversations": self.snapshot()})

    def disconnect(self, code):
        if self.joined:
            async_to_sync(self.channel_layer.group_discard)(
                OPERATORS_GROUP, self.channel_name
            )

    def receive(self, text_data=None, bytes_data=None, **kwargs):
        # Клиент присылает только heartbeat. Всё остальное игнорируем.
        if bytes_data is not None or not text_data:
            return
        if len(text_data.encode("utf-8")) > 1024:
            return
        try:
            content = self.decode_json(text_data)
        except (ValueError, TypeError):
            return
        if isinstance(content, dict) and content.get("type") == "ping":
            self.send_json({"type": "pong"})

    def snapshot(self):
        expire_stale_presence()
        result = []
        conversations = (
            Conversation.objects.filter(
                messages__isnull=False,
                status=Conversation.Status.OPEN,
            )
            .select_related("user")
            .distinct()[:50]
        )
        for conversation in conversations:
            last = conversation.messages.order_by("-id").first()
            if last:
                result.append(summary(conversation, last))
        return result

    def inbox_update(self, event):
        self.send_json({"type": "update", "conversation": event["conversation"]})

    def presence_update(self, event):
        self.send_json({"type": "presence", "presence": event["presence"]})
