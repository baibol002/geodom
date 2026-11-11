from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import dialog, llm, tools, vision
from .api import ChatThrottle
from .models import AiChat, AiMessage

SUGGESTIONS = [
    "Найди двушку в Джале до 80 000 $",
    "Сколько стоит квартира 65 м² в центре, 3 комнаты?",
    "Сниму однокомнатную квартиру до 400 $ в месяц",
    "Find a 3-room flat in Asanbai under $120,000",
    "Приложите фото комнаты: определю состояние ремонта или покажу, как она будет выглядеть после ремонта",
]
MAX_PHOTOS = 5


def _chat(request, create=False):
    if not request.session.session_key:
        if not create:
            return None
        request.session.save()
    chat = AiChat.objects.filter(session_key=request.session.session_key).order_by("-created_at").first()
    if chat is None and create:
        chat = AiChat.objects.create(session_key=request.session.session_key,
                                     user=request.user if request.user.is_authenticated else None)
    return chat


def _fallback(chat, text, photo):
    """Без локальной модели отвечает упрощённый помощник проекта, а фото проверяет своя нейросеть."""
    state = chat.state or dialog.new_state()
    reply = dialog.respond(state, dialog.mask(text)) if text else {"text": "", "shown_ids": []}
    chat.state = state
    chat.save(update_fields=["state"])
    lines = [reply["text"]] if reply["text"] else []
    used = []
    if photo is not None:
        result = tools.analyze_photo(photo)
        used.append("analyze_photo")
        lines.append(result.get("error") or f"По фото ремонт похож на «{result['condition']}», "
                                            f"уверенность {result['confidence_pct']}%.")
    return {"text": "\n\n".join(lines), "cards": dialog.cards(state, reply.get("shown_ids") or []), "image": None, "tools": used}


def ai_chat(request):
    working, status = llm.status()
    if request.method == "POST":
        if request.POST.get("action") == "reset":
            AiChat.objects.filter(session_key=request.session.session_key or "-").delete()
            return redirect("ai_chat")
        text = request.POST.get("message", "").strip()[:800]
        photo = request.FILES.get("photo")
        if not (text or photo):
            return redirect("ai_chat")
        if not ChatThrottle().allow_request(request, None):
            messages.warning(request, "Слишком много сообщений: не больше 20 в минуту.")
            return redirect("ai_chat")
        chat = _chat(request, create=True)
        history = [(m.role, llm.remember(m.text, m.cards) if m.role == "assistant" else m.text) for m in chat.messages.all()]
        asked = AiMessage.objects.create(chat=chat, role="user", text=text, photo=photo or "")
        image = asked.photo.path if asked.photo else None
        try:
            reply = llm.answer(history, text or "Посмотри фото.", image) if working else _fallback(chat, text, image)
        except llm.Unavailable as e:
            status, working = str(e), False
            reply = _fallback(chat, text, image)
        AiMessage.objects.create(chat=chat, role="assistant", text=reply["text"], cards=reply["cards"],
                                 image=reply["image"] or "", tools=reply["tools"])
        return redirect(reverse("ai_chat") + "#last")
    chat = _chat(request)
    history = list(chat.messages.all()) if chat else []
    return render(request, "ai/chat.html", {"history": history, "working": working, "status": status,
                                            "suggestions": SUGGESTIONS, "tab": "chat"})


def camera(request):
    return render(request, "ai/camera.html", {"tab": "camera"})


def _classify_files(files):
    results = []
    for f in files[:MAX_PHOTOS]:
        try:
            results.append(vision.classify(f))
        except vision.Unavailable as e:
            return {"error": str(e)}
    verdict = vision.majority(results)
    return verdict or {"error": "Фото не получено."}


@require_POST
def photo_check(request):
    """Состояние ремонта по фото: для формы объявления и для камеры."""
    return JsonResponse(_classify_files(request.FILES.getlist("photo")))
