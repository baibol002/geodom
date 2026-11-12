"""GeoDom AI: открытая модель через Ollama на этом компьютере сама решает, какие инструменты вызвать."""
import json
import re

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
    cards, image, used, cost_args = [], None, [], {}
    for _ in range(MAX_STEPS):
        message = _call(messages)
        calls = message.get("tool_calls") or []
        if not calls:
            reply = {"text": message.get("content", "").strip(), "cards": cards, "image": image, "tools": used}
            return renovation_guard(history, text, reply, cost_args)
        messages.append(message)
        for call in calls:
            name = call["function"]["name"]
            args = call["function"].get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if name == "renovation_cost":
                cost_args = args
            result, found, picture = tools.run(name, args, photo)
            used.append(name)
            cards = found or cards
            image = picture or image
            messages.append({"role": "tool", "tool_name": name, "content": json.dumps(result, ensure_ascii=False)})
    return {"text": "Не получилось ответить за несколько шагов. Переформулируйте вопрос.", "cards": cards, "image": image,
            "tools": used}


# Стоимость ремонта — это арифметика. Модель решает, что пора считать, а площадь и уровень берём из слов
# пользователя, и текст с суммой собирает программа: так модель не выдумает площадь и не ошибётся в нулях.
AREA = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:м²|м2|кв\.?\s*м|квм|кв(?![а-яё])|квадрат|метр|м(?![а-яё])|m2|sq)", re.I)
BARE_NUMBER = re.compile(r"^\s*(?:около|примерно|где-то)?\s*(\d+(?:[.,]\d+)?)\s*$", re.I)
LEVEL_WORDS = {"cosmetic": ("косметич", "освеж", "бюджетн", "недорог", "дешев", "cosmetic"),
               "premium": ("премиум", "премиал", "дизайнерск", "люкс", "дорог", "журнал", "premium"),
               "euro": ("евро", "стандарт", "euro")}
ASK_AREA = "Сколько квадратных метров помещение? Посчитаю, во сколько обойдётся ремонт."
GENERATED = "Готово: так комната может выглядеть после ремонта. Картинка сгенерирована нейросетью и показывает идею, а не проект."


def _number(match):
    value = float(match.group(1).replace(",", "."))
    return value if 1 <= value <= 1000 else None


def find_area(text, asked=False):
    """Площадь из реплики. Голое число («18») считаем площадью, только если её только что спросили."""
    match = AREA.search(text or "")
    if match:
        return _number(match)
    match = BARE_NUMBER.match(text or "") if asked else None
    return _number(match) if match else None


def find_level(text):
    low = (text or "").lower()
    for level, words in LEVEL_WORDS.items():
        if any(w in low for w in words):
            return level
    return None


def _cost_context(history):
    """Последний ответ помощника был про ремонт: спрашивал площадь или называл стоимость."""
    last = next((content for role, content in reversed(history) if role == "assistant" and content), "")
    return ("квадратных метров" in last) or ("сом за м²" in last), last


def renovation_guard(history, text, reply, cost_args):
    used = reply["tools"]
    in_context, last = _cost_context(history)
    area = find_area(text, asked="квадратных метров" in last)
    for role, content in reversed(history):
        if area is None and role == "user":
            area = find_area(content)
    level = find_level(text)
    if "renovation_cost" in used or (not used and in_context and (level or find_area(text, asked=True))):
        level = level or cost_args.get("level") or find_level(last) or "euro"
        result = tools.renovation_cost(area, level) if area else {}
        reply["text"] = tools.cost_text(result) if "total_kgs" in result else ASK_AREA
        if "renovation_cost" not in used:
            used.append("renovation_cost")
    elif "generate_renovation" in used and find_area(text):
        result = tools.renovation_cost(find_area(text), level or "euro")
        head = GENERATED if reply["image"] else reply["text"].split("Сколько квадратных")[0].strip()
        reply["text"] = f"{head} {tools.cost_text(result)}".strip()
        used.append("renovation_cost")
    elif "generate_renovation" in used and reply["image"] and "квадратных метров" not in reply["text"]:
        reply["text"] = f"{reply['text']} {ASK_AREA}".strip()
    return reply
