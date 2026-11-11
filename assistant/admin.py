from django.contrib import admin

from .models import ChatMessage, ChatSession


@admin.register(ChatSession)
class ChatSessionAdmin(admin.ModelAdmin):
    list_display = ("id", "save_profile", "created_at", "updated_at")
    list_filter = ("save_profile",)
    readonly_fields = ("id", "user", "state", "save_profile", "created_at", "updated_at")


@admin.register(ChatMessage)
class ChatMessageAdmin(admin.ModelAdmin):
    list_display = ("session", "role", "intent", "created_at", "text")
    list_filter = ("role", "intent")
    readonly_fields = ("session", "role", "text", "intent", "slots", "shown_ids", "created_at")
