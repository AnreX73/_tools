# Чат с посетителями

## Что это

Диалог между посетителем сайта и сотрудником: текст, фото и голосовые
сообщения до 60 секунд. Гость привязан к серверной Django-сессии, сотрудник
отвечает из виджета на любой странице или со страницы «Диалоги».

Посетитель считается «в чате», пока у него открыта панель чата и живо
WebSocket-соединение. Диалог можно закрыть вручную или автоматически; закрытие
мягкое — история сохраняется, а новое сообщение посетителя возвращает диалог в
работу.

Стек: Django 5.2, Channels, Redis, Alpine.js, django-q2, imageio-ffmpeg.

## Точки входа

### HTTP

| Метод | URL | Доступ | Назначение |
|---|---|---|---|
| POST | `/chat/start/` | любой посетитель | создать/переиспользовать диалог, вернуть `socket_path`; закрытый диалог открыть снова |
| POST | `/chat/upload/` | сессия с диалогом | фото или голосовое посетителя |
| GET | `/chat/operator/` | `is_staff` + `chat.reply_conversation` | инбокс с фильтром `?status=open\|closed\|all` |
| GET | `/chat/operator/<uuid>/` | `is_staff` + `chat.reply_conversation` | тред диалога |
| POST | `/chat/operator/<uuid>/upload/` | `is_staff` + `chat.reply_conversation` | фото или голосовое сотрудника |
| POST | `/chat/operator/<uuid>/status/` | `is_staff` + `chat.reply_conversation` | закрыть/переоткрыть диалог |
| GET | `/chat/push/vapid-public-key/` | любой | публичный VAPID-ключ |
| POST | `/chat/push/subscribe/` | посетитель или сотрудник | сохранить push-подписку |
| POST | `/chat/push/unsubscribe/` | любой | удалить push-подписку сессии |

### WebSocket

| URL | Доступ | Назначение |
|---|---|---|
| `/ws/chat/` | сессия с диалогом | поток посетителя: история, сообщения, статус |
| `/ws/chat/operator/` | `is_staff` + `chat.reply_conversation` | снимок и живые обновления инбокса |
| `/ws/chat/operator/<uuid>/` | `is_staff` + `chat.reply_conversation` | тред сотрудника, presence и статус |

Клиент присылает `{"type": "ping", "client_id": "..."}`. Сервер отвечает
`pong`; посетительский ping одновременно обновляет присутствие. Текстовое
сообщение отправляется как `{"type": "message", "text": "...", "client_id": "..."}`.

## Модели

`Conversation`:

- `id` — UUID, ключ диалога хранится только в серверной сессии;
- `user` — аккаунт, если посетитель авторизован;
- `status` — `open` / `closed`;
- `visitor_online`, `visitor_last_seen` — присутствие;
- `closed_at`, `closed_by` — кто и когда закрыл;
- `created_at`, `updated_at`.

`Message`:

- `conversation`, `client_id`, `is_staff`, `author`;
- `text` до 2000 символов;
- `image` — WebP после серверной обработки;
- `audio`, `audio_duration` — MP3 после ffmpeg;
- constraint: сообщение обязано иметь текст, фото или аудио;
- unique constraint `(conversation, is_staff, client_id)` защищает от дублей.

`PushSubscription` привязан к сессии, пользователю и/или диалогу. Он
используется существующей реализацией `chat/push.py`.

## Присутствие

- Клиент шлёт ping каждые 20 секунд, пока панель открыта.
- Сервер пишет `visitor_last_seen` не чаще раза в `CHAT_PRESENCE_TIMEOUT // 3`
  секунд (минимум 5).
- `is_visitor_online` вычисляется при чтении: флаг `visitor_online` и
  `visitor_last_seen` не старше `CHAT_PRESENCE_TIMEOUT` (по умолчанию 60 секунд).
- Задача `chat_sweep_visitor_presence` каждую минуту снимает устаревший флаг и
  рассылает операторам событие `presence`.
- Закрытие одной вкладки не объявляет посетителя офлайн: это делает sweep после
  таймаута.

## Статусы диалога

- `open` — можно писать обеим сторонам.
- `closed` — сотрудник не может писать до переоткрытия; посетитель может
  вернуть диалог своим сообщением.
- `POST /chat/start/` переоткрывает закрытый диалог, сохраняя историю.
- `POST /chat/operator/<uuid>/status/` закрывает или открывает диалог вручную.
- Задача `chat_close_idle_conversations` каждый час закрывает открытые диалоги,
  где последнее сообщение старше `CHAT_IDLE_CLOSE_HOURS` (24 часа) и посетитель
  офлайн.

## Хранение

Задача `cleanup_old_chat_conversations` запускается ежедневно:

- гости без аккаунта — 7 дней после последнего сообщения;
- авторизованные клиенты — 45 дней;
- диалоги без сообщений — 12 часов.

Файлы фото и аудио удаляются вместе с сообщениями через `django-cleanup`.

## Настройки

```python
CHAT_PRESENCE_TIMEOUT = 60       # секунд без heartbeat
CHAT_IDLE_CLOSE_HOURS = 24      # часов до автозакрытия
```

Обе настройки читаются из окружения с этими значениями по умолчанию.
`CHANNEL_LAYERS` и `CACHES` используют Redis; для тестов подменяются на
in-memory backend и locmem.

## Frontend

- `chat/static/chat/js/chat.js` — Alpine-компоненты `supportChat` и
  `operatorInbox`: WebSocket, heartbeat, фото, MediaRecorder, аудиоплеер,
  закрытие/переоткрытие диалога.
- `chat/static/chat/css/chat.css` — виджет и страницы оператора; использует
  токены `--panel`, `--accent`, `--border`, `--text` из `style.css`, поэтому
  поддерживает светлую и тёмную тему.
- `chat/templates/chat/widget.html` — виджет посетителя.
- `chat/templates/chat/operator_widget.html` — плавающий инбокс сотрудника.
- `chat/templates/chat/messages.html` — общий тред.
- `chat/templates/chat/inbox.html`, `conversation.html` — полные страницы.

`shop/templates/shop/base.html` подключает `chat/css/chat.css`,
`chat/js/chat.js` до Alpine и добавляет `<meta name="csrf-token">`. Виджет
оператора включается только при `request.user.is_staff and perms.chat.reply_conversation`.

## Фоновые задачи

Расписания создаются миграцией `chat.0004_schedule_chat_tasks`:

| Имя | Функция | Период |
|---|---|---|
| `cleanup_old_chat_conversations` | `chat.tasks.cleanup_old_conversations` | ежедневно |
| `chat_sweep_visitor_presence` | `chat.tasks.sweep_visitor_presence` | каждую минуту |
| `chat_close_idle_conversations` | `chat.tasks.close_idle_conversations` | каждый час |

Нужен запущенный `python manage.py qcluster`. Без воркера presence при чтении
остаётся корректным, но события об офлайне и автозакрытие не работают.

## Деплой

1. `python manage.py migrate` — схема и расписания.
2. Пересобрать `web` и `qcluster`, чтобы подхватить новый код:
   `docker compose up -d --build web qcluster`.
3. `python manage.py collectstatic --noinput` (entrypoint web делает это сам).
4. Проверить, что reverse proxy передаёт WebSocket Upgrade.
5. Обновить страницу с жёстким кэшем, чтобы браузер взял новые JS/CSS.

## Проверка

```sh
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test chat --settings=chat.test_settings
node --check chat/static/chat/js/chat.js
ruff check chat
```

Тесты используют PostgreSQL проекта, `InMemoryChannelLayer`, locmem cache и
MD5-хеширование паролей. Push-доставка замокана; реальные уведомления и UI
проверяются в браузере по HTTPS.
