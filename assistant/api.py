"""POST /api/chat/ и /api/chat/feedback/. Сессия передаётся в session_id; без него создаётся новая."""
import uuid

from django.urls import path
from rest_framework.authentication import CSRFCheck
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from config.api import error
from realty.models import Property

from . import dialog
from .models import ChatSession

MAX_MESSAGE = 500


class ChatThrottle(SimpleRateThrottle):
    """Лимит 20 сообщений в минуту и для API, и для страницы, иначе страница обходила бы его."""
    scope = "chat"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


def _csrf(request):
    """DRF проверяет CSRF только у вошедших; ТЗ требует защиту всех POST, поэтому проверяем и у анонима."""
    check = CSRFCheck(lambda r: None)
    check.process_request(request)
    if check.process_view(request, None, (), {}):
        raise PermissionDenied("Нет действительного CSRF-токена: откройте страницу /chat/ и передайте токен в заголовке X-CSRFToken.")


def _find(raw, user=None):
    """(сессия, ошибка). Пустой session_id в чате создаёт новую сессию."""
    if raw in (None, ""):
        return dialog.open_session(user), None
    try:
        session = ChatSession.objects.filter(pk=uuid.UUID(str(raw))).first()
    except ValueError:
        return None, error("bad_session", "session_id должен быть UUID.")
    return (session, None) if session else (None, error("no_session", "Такой сессии нет.", 404))


class Chat(APIView):
    throttle_classes = [ChatThrottle]

    def post(self, request):
        _csrf(request._request)
        text = str(request.data.get("message", "")).strip()
        if not text:
            return error("empty_message", "Поле message не заполнено.")
        if len(text) > MAX_MESSAGE:
            return error("long_message", f"Сообщение длиннее {MAX_MESSAGE} символов.")
        session, problem = _find(request.data.get("session_id"), request.user)
        if problem:
            return problem
        return Response({"session_id": str(session.pk), **dialog.say(session, text)})


class Feedback(APIView):
    def post(self, request):
        _csrf(request._request)
        if not request.data.get("session_id"):
            return error("no_session", "Поле session_id не заполнено.")
        session, problem = _find(request.data["session_id"])
        if problem:
            return problem
        reaction = request.data.get("reaction")
        if reaction not in ("like", "dislike"):
            return error("bad_reaction", "reaction должен быть like или dislike.")
        reason = str(request.data.get("reason", ""))
        if reason and reason not in dict(dialog.REASONS):
            return error("bad_reason", "Неизвестная причина. Допустимо: " + ", ".join(dict(dialog.REASONS)))
        try:
            pk = int(request.data.get("property_id"))
        except (TypeError, ValueError):
            return error("bad_property", "property_id должен быть числом.")
        if not Property.objects.filter(pk=pk).exists():
            return error("no_property", "Такого объявления нет.", 404)
        return Response({"session_id": str(session.pk), "ok": True, **dialog.react(session, pk, reaction, reason)})


urlpatterns = [path("chat/", Chat.as_view(), name="api_chat"), path("chat/feedback/", Feedback.as_view(), name="api_chat_feedback")]
