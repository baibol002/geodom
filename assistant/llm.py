"""GeoDom AI: открытая модель через Ollama на этом компьютере сама решает, какие инструменты вызвать."""
import json

import requests
from django.conf import settings

from . import tools

SYSTEM = (
    "Ты GeoDom AI, помощник по недвижимости Бишкека. Отвечай на языке пользователя (русский или английский), "
    "коротко и по делу. Объявления ищи только инструментом search_listings, цену оценивай только инструментом "
    "estimate_price, цены района и прогноз бери только из market_stats: не выдумывай объявления, цены и адреса. Если пользователь приложил фото, можешь вызвать "
    "analyze_photo или generate_renovation, а стоимость ремонта считай инструментом renovation_cost (если площадь не названа, спроси её). Любую оценку цены подписывай как оценку модели, а не гарантию. "
    "Ты программа, не человек. На вопросы не о недвижимости вежливо отказывай."
)
MAX_STEPS = 5
HISTORY = 12


class Unavailable(Exception):
    pass


def status():
    """(работает ли, пояснение). Ollama должна быть запущена и модель скачана."""
    try:
        names = [m["name"] for m in requests.get(f"{settings.OLLAMA_URL}/api/tags", timeout=2).json().get("models", [])]
    except (requests.RequestException, ValueError):
        return False, "Локальная модель не запущена: Ollama не отвечает."
    wanted = settings.OLLAMA_MODEL
    if not any(n == wanted or n.split(":")[0] == wanted.split(":")[0] for n in names):
        return False, f"Ollama работает, но модель {wanted} не скачана."
    return True, f"Отвечает модель {wanted} на этом компьютере."


def remember(text, cards=None):
    """Реплика помощника для истории. Карточки модель не видит, поэтому дописываем их коротко: тогда
    «оцени второй вариант» понятно и через несколько сообщений. Тот же формат в обучающих диалогах."""
    if not cards:
        return text
    lines = [f"{i}) {c['title']}, {c.get('district') or 'район не указан'}, {c.get('rooms') or '?'}-комн., "
             f"{c.get('area') or '?'} м², {round(c['price_usd'] or 0)} $" for i, c in enumerate(cards, 1)]
    return f"{text}\n[показаны варианты: {'; '.join(lines)}]"


def _call(messages):
    try:
        response = requests.post(f"{settings.OLLAMA_URL}/api/chat", timeout=settings.OLLAMA_TIMEOUT, json={
            "model": settings.OLLAMA_MODEL, "messages": messages, "tools": tools.SCHEMAS, "stream": False,
            "options": {"temperature": 0.3}})
        response.raise_for_status()
        return response.json()["message"]
    except (requests.RequestException, ValueError, KeyError) as e:
        raise Unavailable(f"Локальная модель не ответила: {type(e).__name__}") from None


def answer(history, text, photo=None):
    """history — [(роль, текст)]. Вернуть {text, cards, image, tools}."""
    note = " [к сообщению приложено фото]" if photo is not None else ""
    messages = [{"role": "system", "content": SYSTEM}]
    messages += [{"role": role, "content": content} for role, content in history[-HISTORY:] if content]
    messages.append({"role": "user", "content": text + note})
    cards, image, used = [], None, []
    for _ in range(MAX_STEPS):
        message = _call(messages)
        calls = message.get("tool_calls") or []
        if not calls:
            return {"text": message.get("content", "").strip(), "cards": cards, "image": image, "tools": used}
        messages.append(message)
        for call in calls:
            name = call["function"]["name"]
            args = call["function"].get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args or "{}")
            result, found, picture = tools.run(name, args, photo)
            used.append(name)
            cards = found or cards
            image = picture or image
            messages.append({"role": "tool", "tool_name": name, "content": json.dumps(result, ensure_ascii=False)})
    return {"text": "Не получилось ответить за несколько шагов. Переформулируйте вопрос.", "cards": cards, "image": image,
            "tools": used}
