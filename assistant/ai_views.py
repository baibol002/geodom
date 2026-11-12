from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import dialog, llm, tools, vision
from .api import ChatThrottle
from .models import AiChat, AiMessage

MAX_PHOTOS = 5


def _round(value, step):
    return int(round(value / step) * step)


def starter_suggestions():
    """Примеры для пустого чата из самой базы: районы, где больше всего объявлений, и их настоящие цены."""
    from django.conf import settings
    from django.core.cache import cache
    from django.db.models import Count

    from realty import selectors

    def load():
        sale = selectors.base_qs({"deal": "sale", "ptype": "apartment", "clean": "1"}).exclude(district="")
        top = [d for d, _ in sale.values_list("district").annotate(n=Count("id")).order_by("-n")[:3]]
        if not top:
            return ["Найди двушку до 90 000 $", "Сколько стоит квартира 60 м²?", f"Какие цены в {settings.CITY_NAME}е?"]
        twos = sorted(sale.filter(district=top[0], rooms=2).values_list("price_usd", flat=True))
        budget = _round(twos[len(twos) // 2], 5000) if twos else 90000
        rent = sorted(selectors.base_qs({"deal": "rent", "ptype": "apartment", "rooms": ["1"], "clean": "1"}).values_list("price_usd", flat=True))
        out = [f"Найди двушку в районе {top[0]} до {budget:,} $".replace(",", " "),  # неразрывные пробелы: «115 000 $» не рвётся
               f"Сколько стоит квартира 60 м² в районе {top[-1]}?"]
        if rent:
            out.append(f"Сниму однушку до {_round(rent[len(rent) // 2], 50)} $ в месяц")
        out.append(f"Какие цены в районе {top[1] if len(top) > 1 else top[0]} и что будет через полгода?")
        return out
    return cache.get_or_set("chat:starters", load, 600)


def starter_districts():
    """Районы, где больше всего объявлений на продажу."""
    from django.db.models import Count

    from realty import selectors
    sale = selectors.base_qs({"deal": "sale", "ptype": "apartment", "clean": "1"}).exclude(district="")
    return [d for d, _ in sale.values_list("district").annotate(n=Count("id")).order_by("-n")[:3]]


def followups(message):
    """Что спросить дальше — по тому, что помощник только что сделал."""
    if message is None or message.role != "assistant":
        return []
    tools_used, cards = set(message.tools or []), message.cards or []
    district = next((c.get("district") for c in cards if c.get("district")), "")
    where = f" в районе {district}" if district else " в этом районе"
    asked = (message.text or "").lower()
    # Уточняющий вопрос помощника — кнопки с готовыми ответами на него
    if "покупаете или снимаете" in asked:
        return ["Купить", "Снять"]
    if "какой бюджет" in asked:
        return ["до 60 000 $", "до 90 000 $", "до 120 000 $", "бюджет не важен"]
    if "какой район" in asked:
        return [d for d in (starter_districts() or [])][:3] + ["любой район"]
    if cards and "search_listings" not in tools_used:
        tools_used.add("search_listings")  # упрощённый помощник показывает варианты без отметки инструмента
    if "search_listings" in tools_used and cards:
        return ["Оцени первый вариант", "Покажи подешевле", "Только не первый этаж", f"Какие цены{where}?"]
    if "search_listings" in tools_used:
        return ["Подними бюджет на 10%", "Ищи в любом районе", "А если снять, а не купить?"]
    if "estimate_price" in tools_used:
        return ["Найди похожие объявления", f"Какой прогноз цен{where}?"]
    if "market_stats" in tools_used:
        return ["Найди двушку в этом районе", "А где дешевле?", "Сколько стоит аренда там же?"]
    if "analyze_photo" in tools_used:
        from django.conf import settings
        return ["Покажи, как будет после ремонта"] if settings.HEAVY_AI else []
    return []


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
    chips = followups(history[-1]) if history else starter_suggestions()
    return render(request, "ai/chat.html", {"history": history, "working": working, "status": status,
                                            "suggestions": chips, "tab": "chat"})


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
