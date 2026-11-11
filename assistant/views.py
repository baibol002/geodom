from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import escape

from realty.templatetags.geodom import num, usd

from . import dialog
from .api import ChatThrottle
from .models import ChatSession

HISTORY = 40
POINT = "#14181c"  # показанные варианты тёмные, как точный адрес на главной карте


def _current(request):
    pk = request.session.get("chat_id")
    return ChatSession.objects.filter(pk=pk).first() if pk else None


def _session(request):
    """Сессия создаётся при первом сообщении: простой заход на страницу не оставляет строк в базе."""
    session = _current(request)
    if session is None:
        session = dialog.open_session(request.user)
        request.session["chat_id"] = str(session.pk)
    return session


def _points(options):
    return [[o["lat"], o["lng"], POINT, escape(f"{o['number']}. {o['title']}: {usd(o['price_usd'])}, {num(o['area'])} м²"), o["url"], 7]
            for o in options if o["lat"] is not None and o["lng"] is not None]


def _post(request):
    action = request.POST.get("action", "say")
    if action == "delete_profile":
        if request.user.is_authenticated:
            dialog.delete_profile(request.user)
            request.session.pop("chat_id", None)
            messages.info(request, "Профиль и привязанные к нему диалоги удалены.")
        return
    if action == "profile":
        if request.user.is_authenticated:
            dialog.set_profile(_session(request), request.user, bool(request.POST.get("consent")))
        return
    session = _session(request)
    if action == "say":
        text = request.POST.get("message", "").strip()
        if text:
            if ChatThrottle().allow_request(request, None):
                dialog.say(session, text)
            else:
                messages.warning(request, "Слишком много сообщений: не больше 20 в минуту. Подождите немного.")
    elif action == "drop":
        dialog.forget_condition(session, request.POST.get("key", ""))
    elif action == "reset":
        dialog.reset(session)
    elif action in ("like", "dislike"):
        try:
            pk = int(request.POST.get("property_id", ""))
        except ValueError:
            return
        if pk in dialog.load(session)["shown"]:
            dialog.react(session, pk, action, request.POST.get("reason", "") if action == "dislike" else "")


def chat(request):
    if request.method == "POST":
        _post(request)
        return redirect(reverse("chat") + "#last")
    session = _current(request)
    state = dialog.load(session) if session else dialog.new_state()
    history = list(session.messages.order_by("-created_at", "-id")[:HISTORY])[::-1] if session else []
    options = dialog.cards(state, state["last"])
    return render(request, "assistant/chat.html", {
        "intro": dialog.INTRO, "history": history, "options": options, "points": _points(options),
        "conditions": dialog.conditions(state), "reasons": dialog.REASONS, "session": session,
        "from_profile": bool(session and session.save_profile), "note": dialog.MODEL_NOTE,
    })
