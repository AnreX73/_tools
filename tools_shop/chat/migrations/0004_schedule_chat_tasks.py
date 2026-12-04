from django.db import migrations

CLEANUP_NAME = "cleanup_old_chat_conversations"
CLEANUP_FUNC = "chat.tasks.cleanup_old_conversations"
SWEEP_NAME = "chat_sweep_visitor_presence"
SWEEP_FUNC = "chat.tasks.sweep_visitor_presence"
CLOSE_NAME = "chat_close_idle_conversations"
CLOSE_FUNC = "chat.tasks.close_idle_conversations"


def forwards(apps, schema_editor):
    """Добавляет фоновые задачи чата в расписание django-q."""
    Schedule = apps.get_model("django_q", "Schedule")
    Schedule.objects.get_or_create(
        name=CLEANUP_NAME,
        defaults={
            "func": CLEANUP_FUNC,
            "schedule_type": "D",  # DAILY
            "repeats": -1,
        },
    )
    Schedule.objects.get_or_create(
        name=SWEEP_NAME,
        defaults={
            "func": SWEEP_FUNC,
            "schedule_type": "I",  # MINUTES
            "minutes": 1,
            "repeats": -1,
        },
    )
    Schedule.objects.get_or_create(
        name=CLOSE_NAME,
        defaults={
            "func": CLOSE_FUNC,
            "schedule_type": "H",  # HOURLY
            "repeats": -1,
        },
    )


def backwards(apps, schema_editor):
    Schedule = apps.get_model("django_q", "Schedule")
    Schedule.objects.filter(
        name__in=[CLEANUP_NAME, SWEEP_NAME, CLOSE_NAME],
        func__in=[CLEANUP_FUNC, SWEEP_FUNC, CLOSE_FUNC],
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("chat", "0003_conversation_closed_at_conversation_closed_by_and_more"),
        (
            "django_q",
            "0019_alter_task_options_alter_ormq_key_alter_ormq_lock_and_more",
        ),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
