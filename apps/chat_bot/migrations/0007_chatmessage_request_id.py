from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('chat_bot', '0006_chatratelimituser')]

    operations = [
        migrations.AddField(
            model_name='chatmessage',
            name='request_id',
            field=models.UUIDField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='chatmessage',
            name='response_status',
            field=models.CharField(max_length=32, blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='chatmessage',
            name='analysis_source',
            field=models.CharField(max_length=16, blank=True, editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name='chatmessage',
            constraint=models.UniqueConstraint(
                fields=('session', 'request_id', 'message_type'),
                name='chat_message_once_per_request',
            ),
        ),
    ]
