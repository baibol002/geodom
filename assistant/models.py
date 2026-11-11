import uuid

from django.conf import settings
from django.db import models


class ChatSession(models.Model):
    """Диалог. Имён не храним; профиль между сессиями — только у вошедшего и только с его согласия."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE)
    state = models.JSONField(default=dict)  # условия, показанные и отвергнутые варианты
    save_profile = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "chat_session"


class ChatMessage(models.Model):
    ROLES = [("user", "Пользователь"), ("bot", "Помощник")]

    session = models.ForeignKey(ChatSession, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=4, choices=ROLES)
    text = models.TextField()
    intent = models.CharField(max_length=30, blank=True)
    slots = models.JSONField(default=dict)
    shown_ids = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "chat_message"
        ordering = ["created_at", "id"]


class AiChat(models.Model):
    """Диалог с GeoDom AI. У гостя он привязан к ключу сессии браузера, у вошедшего ещё и к пользователю."""

    session_key = models.CharField(max_length=40, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE)
    state = models.JSONField(default=dict)  # условия упрощённого помощника, если локальная модель не запущена
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Диалог GeoDom AI"
        verbose_name_plural = "Диалоги GeoDom AI"


class AiMessage(models.Model):
    ROLES = [("user", "Пользователь"), ("assistant", "GeoDom AI")]

    chat = models.ForeignKey(AiChat, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=10, choices=ROLES)
    text = models.TextField(blank=True)
    photo = models.ImageField(upload_to="chat/%Y/%m/", blank=True)
    image = models.CharField(max_length=300, blank=True)  # сгенерированная картинка в папке media
    cards = models.JSONField(default=list)
    tools = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
