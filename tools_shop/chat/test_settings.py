from tools_shop.settings import *  # noqa: F403

# Проект использует PostgreSQL-специфичные миграции (orders.0002), поэтому
# тестовая БД тоже PostgreSQL. Меняем только внешние зависимости чата.
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
