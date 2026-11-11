from django.urls import path

from . import ai_views, views

urlpatterns = [
    path("chat/", views.chat, name="chat"),
    path("ai/chat/", ai_views.ai_chat, name="ai_chat"),
    path("ai/camera/", ai_views.camera, name="ai_camera"),
    path("ai/photo/", ai_views.photo_check, name="ai_photo"),
]
