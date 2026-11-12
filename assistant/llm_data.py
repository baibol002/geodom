"""Обучающие диалоги для своей модели GeoDom AI.

Реплики пользователей берём из шаблонов corpus.py (на них учился прежний разбор чата) и своих шаблонов ниже.
На каждую реплику вызываем настоящий инструмент на нашей базе и пишем ответ по его результату.
Модель учится трём вещам: какой инструмент вызвать, с какими параметрами и как пересказать результат, ничего не выдумывая.

Формат совпадает с тем, что модель видит на сайте (llm.answer): системная подсказка, история только текстом
(показанные варианты дописаны через llm.remember), текущая реплика, вызов инструмента, его ответ, итоговый текст.
"""
import json
import random

from django.conf import settings

from realty.normalize import DISTRICTS

from . import corpus, dialog, llm, nlu, tools, vision

PHOTO = " [к сообщению приложено фото]"
ROOM_WORDS = {1: ["однушку", "однокомнатную", "1-комнатную"], 2: ["двушку", "двухкомнатную", "2-комнатную"],
              3: ["трёшку", "трёхкомнатную", "3-комнатную"], 4: ["четырёхкомнатную", "4-комнатную"]}
CONDITION_WORDS = {"euro": ["с евроремонтом", "евро"], "good": ["с хорошим ремонтом"], "average": ["со средним ремонтом", "с нормальным ремонтом"],
                   "pso": ["в ПСО", "без ремонта", "в черновой отделке"]}
STYLES = ["современный светлый", "скандинавский", "лофт", "минимализм", "классический", "в тёплых тонах", "эко с деревом", ""]
STYLE_ASK = {"современный светлый": "в современном светлом стиле", "скандинавский": "в скандинавском стиле", "лофт": "в стиле лофт",
             "минимализм": "в стиле минимализм", "классический": "в классическом стиле", "в тёплых тонах": "в тёплых тонах",
             "эко с деревом": "в эко-стиле с деревом", "": ""}


def money(value):
    return f"{round(value):,}".replace(",", " ")


def plural(n, one, few, many):
    return dialog.plural(n, one, few, many)


def locative(name):
    loc = name if "мкр" in name else corpus._LOC.get(name, name + "е")
    return f"{'на' if name in corpus._ON else 'в'} {loc}"


def districts():
    return [d for d in DISTRICTS if d != settings.CITY_NAME]


# --- реплики → вызовы инструментов

def search_args(slots, base=None):
    """Разметка corpus.py → параметры search_listings. None, если реплику так не выразить (ориентир вместо района)."""
    if "landmark" in slots:
        return None
    args = dict(base or {})
    deal = slots.get("deal") or args.get("deal")
    if slots.get("deal"):
        args["deal"] = slots["deal"]
    if slots.get("ptype") in ("apartment", "house"):
        args["property_type"] = slots["ptype"]
    rooms = slots.get("rooms") or []
    if len(rooms) == 1:
        args["rooms"] = int(rooms[0].rstrip("+"))
    for key in ("price_max", "price_min"):
        if key in slots:
            args[key] = round(dialog.to_usd(slots[key], slots.get("currency"), deal or "sale"))
    if slots.get("district"):
        args["district"] = slots["district"][0]
    if "area_min" in slots:
        args["area_min"] = slots["area_min"]
    if slots.get("condition"):
        args["condition"] = slots["condition"]
    if slots.get("material"):
        args["material"] = [m for m in slots["material"] if m in ("brick", "panel", "monolith")] or None
    if slots.get("not_first"):
        args["not_first_floor"] = True
    return {k: v for k, v in args.items() if v not in (None, [], "")}


def call(name, args):
    return {"type": "function", "function": {"name": name, "arguments": args}}


def run_tool(name, args, photo_result=None):
    if name in ("analyze_photo", "generate_renovation"):
        return photo_result
    result, cards, _ = tools.run(name, args)
    return result, cards


# --- ответы по результату инструмента

def search_text(result, args, rng, english=False):
    total, shown = result["total"], result["shown"]
    rent = args.get("deal") == "rent"
    if english:
        if not total:
            return "Nothing in the GeoDom database matches these conditions. Try a higher budget, another district or fewer filters."
        lines = [f"{i}) {s['address']}, {s['district'] or 'district not set'}, {s['rooms']}-room, {s['area']} m², ${money(s['price_usd'])}"
                 + ("/month" if rent else "") for i, s in enumerate(shown[:3], 1)]
        return f"Found {total} listing{'s' if total != 1 else ''}. The best value first:\n" + "\n".join(lines) + \
            "\nI can estimate any of them or refine the search."
    if not total:
        hints = []
        if args.get("price_max"):
            hints.append("поднять бюджет")
        if args.get("district"):
            hints.append("посмотреть соседние районы")
        if args.get("condition") or args.get("material") or args.get("not_first_floor"):
            hints.append("убрать требования к ремонту, материалу или этажу")
        if args.get("rooms"):
            hints.append("рассмотреть другое число комнат")
        hint = ", ".join(hints) or "описать условия иначе"
        return rng.choice([f"По этим условиям в базе GeoDom ничего нет. Можно {hint}.",
                           f"Подходящих объявлений не нашлось. Попробуйте {hint}.",
                           f"Таких вариантов сейчас нет. Предлагаю {hint}."])
    where = f" {locative(result['district_used'])}" if result.get("district_used") else ""
    head = rng.choice([f"Нашёл {total} {plural(total, 'вариант', 'варианта', 'вариантов')}{where}.",
                       f"В базе {total} {plural(total, 'подходящее объявление', 'подходящих объявления', 'подходящих объявлений')}{where}.",
                       f"Подходит {total} {plural(total, 'объявление', 'объявления', 'объявлений')}{where}."])
    lines = []
    for i, s in enumerate(shown[:3], 1):
        tail = f" — {s['vs_model']}" if s.get("vs_model") and "нет" not in s["vs_model"] else ""
        lines.append(f"{i}) {s['address']}, {s['district'] or 'район не указан'}, {s['rooms']}-комн., {s['area']} м², "
                     f"{money(s['price_usd'])} ${'/мес' if rent else ''}{tail}")
    order = "Сначала самые выгодные относительно оценки модели:" if total > 1 else "Вот он:"
    end = rng.choice(["Могу оценить любой вариант или уточнить поиск.", "Скажите, какой оценить, или уточните условия.",
                      "Если нужно, оценю цену любого из них.", ""])
    return f"{head} {order}\n" + "\n".join(lines) + (f"\n{end}" if end else "")


def stats_text(result, forecast_first, rng, english=False):
    place, unit = result["place"], result["unit"]
    what = "аренда" if result["deal"] == "rent" else "продажа"
    if english:
        if result.get("error"):
            return f"There are too few listings in {place} for statistics."
        return (f"{place}, {'rent' if result['deal'] == 'rent' else 'sale'}: median {money(result['median_per_m2'])} {unit.replace('в месяц', 'per month')}, "
                f"half of listings between {money(result['p25'])} and {money(result['p75'])}; {result['listings']} listings. "
                "These are asking prices, not deals.")
    parts = []
    if result.get("warning"):
        parts.append(f"Внимание: {result['warning']}.")
    fc = result.get("forecast") or []
    fc_line = ("Прогноз медианы за м²: " + "; ".join(f"через {f['months']} мес. {money(f['per_m2'])} {unit} (интервал {money(f['low'])}–{money(f['high'])})"
                                                     for f in fc) + ".") if fc else ""
    if forecast_first:
        parts.append(fc_line or f"Отдельного прогноза по месту «{place}» пока нет: истории цен мало.")
    if result.get("error"):
        parts.append(f"{place}: мало объявлений для статистики.")
    else:
        parts.append(rng.choice([
            f"{place}, {what}: медиана {money(result['median_per_m2'])} {unit}, половина объявлений от {money(result['p25'])} до {money(result['p75'])}.",
            f"Сейчас {locative(place) if place in DISTRICTS else 'по ' + place} ({what}) медиана {money(result['median_per_m2'])} {unit}, "
            f"обычный разброс {money(result['p25'])}–{money(result['p75'])}."]))
        parts.append(f"Типичный объект: {money(result['median_area'])} м² за {money(result['median_price_usd'])} $; объявлений {result['listings']}.")
    if not forecast_first and fc and rng.random() < 0.5:
        parts.append(fc_line)
    parts.append("Это цены предложения из объявлений, а не сделок.")
    return " ".join(parts)


def estimate_text(result, rng, asked=None, english=False):
    if result.get("error"):
        return f"Оценить не получилось: {result['error']}" if not english else f"Could not estimate: {result['error']}"
    low, high = result["range_usd"]
    if english:
        return (f"GeoDom model estimate: about ${money(result['price_usd'])} (range ${money(low)}–${money(high)}, "
                f"${money(result['per_m2_usd'])}/m²). This is a model estimate, not a guaranteed price.")
    text = rng.choice([f"Оценка модели GeoDom: около {money(result['price_usd'])} $ (диапазон {money(low)}–{money(high)} $, {money(result['per_m2_usd'])} $/м²).",
                       f"Модель оценивает примерно в {money(result['price_usd'])} $, разумный диапазон {money(low)}–{money(high)} $ ({money(result['per_m2_usd'])} $/м²)."])
    if result.get("district"):
        text += f" Район: {result['district']}."
    if asked:
        diff = (asked / result["price_usd"] - 1) * 100
        side = "ниже" if diff < 0 else "выше"
        if asked < low:
            verdict = "Это ниже диапазона: цена выгодная, но проверьте состояние и документы."
        elif asked > high:
            verdict = "Это выше диапазона: есть смысл торговаться."
        else:
            verdict = "Это в пределах диапазона, цена близка к рынку."
        text += f" Цена {money(asked)} $ на {abs(round(diff))}% {side} оценки. {verdict}"
    return text + " " + rng.choice(["Это оценка модели, а не гарантия цены.", "Оценка модели, не гарантия цены."])


# --- примеры

class Builder:
    def __init__(self, seed=7):
        self.rng = random.Random(seed)
        self.rows = []
        self.seen = set()

    def add(self, history, user, steps, kind):
        """steps — [(assistant_message, tool_messages)], последний шаг — текстовый ответ."""
        # одна и та же фраза с разным ответом инструмента (фото) — разные примеры
        key = nlu.clean(user) + "|" + "|".join(h["content"][:40] for h in history) + "|" + str(steps[0][1])[:120]
        if key in self.seen:
            return
        self.seen.add(key)
        messages = [{"role": "system", "content": llm.SYSTEM}, *history, {"role": "user", "content": user}]
        train_from = len(messages)
        for assistant, tool_messages in steps:
            messages.append(assistant)
            messages.extend(tool_messages)
        self.rows.append({"kind": kind, "messages": messages, "train_from": train_from})

    def tool_turn(self, calls, results, final):
        """Ход с вызовами: сообщение с tool_calls, ответы инструментов, потом текст."""
        assistant = {"role": "assistant", "content": "", "tool_calls": [call(n, a) for n, a in calls]}
        replies = [{"role": "tool", "name": n, "content": json.dumps(r, ensure_ascii=False)} for (n, _), r in zip(calls, results)]
        return [(assistant, replies), ({"role": "assistant", "content": final}, [])]

    def search_once(self, text, args, history=(), kind="search", english=False):
        result, cards = run_tool("search_listings", args)
        final = search_text(result, args, self.rng, english)
        self.add(list(history), text, self.tool_turn([("search_listings", args)], [result], final), kind)
        return result, cards, final


def build(n_search=1400, seed=7):
    b = Builder(seed)
    rng = b.rng
    rows = corpus.generate(n=9000, seed=seed)
    by_intent = {}
    for r in rows:
        by_intent.setdefault(r["intent"], []).append(r)

    # 1. Поиск одной репликой
    searches = [(r, search_args(r["slots"])) for r in by_intent["search"]]
    searches = [(r, a) for r, a in searches if a]
    for r, args in searches[:n_search]:
        b.search_once(r["text"], args)

    # 2. Уточнение поиска вторым сообщением и 3. оценка показанного варианта
    refines = [r for r in by_intent["refine"] if search_args(r["slots"]) and not r["slots"].keys() & {"any", "more", "confirm"}]
    for r, args in searches[n_search:n_search + 700]:
        result, cards, final = b.search_once(r["text"], args, kind="search")
        history = [{"role": "user", "content": r["text"]}, {"role": "assistant", "content": llm.remember(final, cards)}]
        roll = rng.random()
        if roll < 0.55:
            ref = rng.choice(refines)
            new = search_args(ref["slots"], base=args)
            if new and new != args:
                b.search_once(ref["text"], new, history, kind="refine")
        elif roll < 0.85 and len(cards) >= 2:
            word, n = rng.choice([w for w in corpus._ORD if w[1] <= len(cards)])
            card = cards[n - 1]
            text = rng.choice([f"оцени {word} вариант", f"{word} по адекватной цене?", f"сколько реально стоит {word}",
                               f"а {word} не переплата?", f"{word} выгодно брать?"])
            est = {"area": card["area"], "deal": args.get("deal", "sale"), "property_type": args.get("property_type", "apartment")}
            if card.get("rooms"):
                est["rooms"] = card["rooms"]
            if card.get("district"):
                est["district"] = card["district"]
            result, _ = run_tool("estimate_price", est)
            final = estimate_text(result, rng, asked=card["price_usd"])
            b.add(history, text, b.tool_turn([("estimate_price", est)], [result], final), "estimate_shown")
        else:
            reaction = rng.choice(by_intent["reaction"])
            reply = rng.choice(["Понял. Уточните, что поменять: район, бюджет, этаж или ремонт, и я поищу снова.",
                                "Хорошо, учту. Могу поискать с другими условиями, скажите какими."]) \
                if reaction["slots"].get("reaction") == "dislike" else \
                rng.choice(["Отлично! Могу оценить этот вариант моделью или найти похожие.",
                            "Рад, что подошло. Открыть карточку можно по ссылке под ответом; если нужно, оценю цену."])
            b.add(history, reaction["text"], [({"role": "assistant", "content": reply}, [])], "reaction")

    # 4. Цены района и прогноз
    for r in by_intent["district_price"][:450] + by_intent["forecast"][:300]:
        slots = r["slots"]
        args = {}
        if slots.get("district"):
            args["district"] = slots["district"][0]
        if slots.get("deal"):
            args["deal"] = slots["deal"]
        if slots.get("ptype") in ("apartment", "house"):
            args["property_type"] = slots["ptype"]
        if len(slots.get("rooms") or []) == 1:
            args["rooms"] = int(slots["rooms"][0].rstrip("+"))
        result, _ = run_tool("market_stats", args)
        final = stats_text(result, r["intent"] == "forecast", rng)
        b.add([], r["text"], b.tool_turn([("market_stats", args)], [result], final), r["intent"])

    # 5. Сравнение двух районов: два вызова сразу
    for _ in range(200):
        p, q = rng.sample(districts()[:16], 2)
        text = rng.choice([f"где дешевле {p} или {q}", f"сравни цены {p} и {q}", f"что дороже: {p} или {q}?",
                           f"{p} против {q} по цене за метр", f"сравни районы {p} и {q} для аренды"])
        deal = "rent" if "аренд" in text else "sale"
        calls = [("market_stats", {"district": p, "deal": deal}), ("market_stats", {"district": q, "deal": deal})]
        results = [run_tool(n, a)[0] for n, a in calls]
        if any(r.get("error") for r in results):
            final = " ".join(stats_text(r, False, rng) for r in results)
        else:
            a, c = sorted(results, key=lambda r: r["median_per_m2"])
            gap = (c["median_per_m2"] / a["median_per_m2"] - 1) * 100
            final = (f"Дешевле {a['place']}: медиана {money(a['median_per_m2'])} {a['unit']} против {money(c['median_per_m2'])} в районе {c['place']} "
                     f"(разница {round(gap)}%). Объявлений: {a['listings']} и {c['listings']}. Это цены предложения, а не сделок.")
        b.add([], text, b.tool_turn(calls, results, final), "compare")

    # 6. Оценка своей квартиры
    for _ in range(500):
        district = rng.choice(districts()[:20])
        deal = "rent" if rng.random() < 0.2 else "sale"
        house = rng.random() < 0.12
        area = rng.choice([32, 38, 42, 45, 48, 52, 56, 60, 64, 68, 72, 78, 85, 95, 110]) if not house else rng.choice([90, 120, 150, 200, 250])
        rooms = None if house else max(1, min(4, round(area / 26)))
        condition = rng.choice(["euro", "good", "average", "pso", None, None])
        floor = rng.choice([None, None, 1, 2, 3, 5, 7, 9, 12])
        obj = rng.choice(["дом", "частный дом"]) if house else rng.choice(ROOM_WORDS[rooms] + ["квартиру"])
        bits = [obj, f"{area} {rng.choice(['м²', 'м2', 'квадратов', 'кв.м', 'метров'])}", locative(district)]
        if condition:
            bits.append(rng.choice(CONDITION_WORDS[condition]))
        if floor:
            bits.append(f"{floor} этаж")
        lead = (rng.choice(["за сколько можно сдать", "сколько брать за аренду", "почём сдавать"]) if deal == "rent" else
                rng.choice(["сколько стоит моя", "оцени", "за сколько продать", "какая цена у", "сколько может стоить", "оцени мою"]))
        text = f"{lead} {' '.join(bits)}"
        args = {"area": area, "deal": deal, "property_type": "house" if house else "apartment", "district": district}
        if rooms:
            args["rooms"] = rooms
        if condition:
            args["condition"] = condition
        if floor:
            args["floor"] = floor
        asked = None
        if deal == "sale" and rng.random() < 0.25:
            asked = rng.choice([45, 55, 65, 75, 85, 95, 110, 130]) * 1000
            text += f", {rng.choice(['прошу', 'хочу выставить за', 'нормально за'])} {asked // 1000} тысяч?"
        result, _ = run_tool("estimate_price", args)
        b.add([], text, b.tool_turn([("estimate_price", args)], [result], estimate_text(result, rng, asked)), "estimate")
    for text in ["сколько стоит моя квартира", "оцени мою квартиру", "сколько стоит квартира", "за сколько продать квартиру",
                 "оцени дом", "сколько можно сдавать мою квартиру", "хочу узнать цену своей квартиры"]:
        b.add([], text, [({"role": "assistant", "content": rng.choice([
            "Назовите площадь, число комнат и район, а ещё лучше этаж и состояние ремонта, и я оценю цену моделью GeoDom.",
            "Чтобы оценить, нужна площадь в м², район и число комнат. Этаж и ремонт сделают оценку точнее."])}, [])], "estimate_ask")

    # 7. Фото: распознавание ремонта и генерация
    ask_photo = ["какой тут ремонт?", "оцени состояние по фото", "это евроремонт?", "что скажешь про ремонт", "посмотри фото",
                 "в каком состоянии квартира", "ремонт хороший?", "Посмотри фото.", "нужен ли тут ремонт", "что за отделка"]
    for _ in range(260):
        if rng.random() < 0.12:
            result = {"error": "Нейросеть по фото ещё не обучена: файла renovation_cnn.pt в папке моделей нет."}
            final = "Сейчас распознать ремонт по фото не получится: нейросеть по фото ещё не подключена. Опишите состояние словами, и я учту его в оценке."
        else:
            code = rng.choice(vision.CLASSES)
            conf = rng.randint(42, 97)
            result = {"condition": vision.LABELS[code], "confidence_pct": conf}
            sure = "модель не очень уверена, лучше загрузить ещё фото других комнат" if conf < 60 else "это вывод по одному снимку"
            final = rng.choice([f"По фото нейросеть видит: {vision.LABELS[code]} (уверенность {conf}%). Учтите, что {sure}.",
                                f"Состояние по фото: {vision.LABELS[code]}, уверенность {conf}%. {sure.capitalize()}."])
        b.add([], rng.choice(ask_photo) + PHOTO, b.tool_turn([("analyze_photo", {})], [result], final), "photo")
    for _ in range(200):
        style = rng.choice(STYLES)
        text = rng.choice(["покажи как будет после ремонта", "сделай ремонт", "как это будет выглядеть с ремонтом",
                           "визуализируй ремонт", "нарисуй эту комнату после ремонта"]) + (f" {STYLE_ASK[style]}" if style else "")
        args = {"style": style} if style else {}
        if rng.random() < 0.15:
            result = {"error": "Генерация ремонта выключена: нужна видеокарта и флаг GEODOM_HEAVY_AI=1."}
            final = "Генерация ремонта сейчас выключена на сервере, поэтому картинку показать не могу. Распознать текущее состояние по фото могу."
        else:
            result = {"image": "/media/renovations/example.png", "note": "картинка сгенерирована"}
            final = rng.choice([f"Готово: так комната может выглядеть после ремонта{' (' + style + ')' if style else ''}. "
                                "Картинка сгенерирована нейросетью и показывает идею, а не проект.",
                                f"Вот вариант ремонта{' в стиле «' + style + '»' if style else ''}. Изображение сгенерировано, размеры и планировка условны."])
        b.add([], text + PHOTO, b.tool_turn([("generate_renovation", args)], [result], final), "generate")
    for text in ["какой тут ремонт?", "сделай ремонт в скандинавском стиле", "оцени ремонт на фото"]:
        b.add([], text, [({"role": "assistant", "content": "Прикрепите фото комнаты кнопкой со скрепкой и отправьте вопрос ещё раз."}, [])], "photo_missing")

    # 7г. Ремонт по фото: картинка, вопрос о площади, расчёт стоимости по рыночным ценам Бишкека
    levels = {"euro": ["евроремонт", "сделай евроремонт", "хочу евроремонт", "как будет с евроремонтом", "покажи евроремонт"],
              "cosmetic": ["косметический ремонт", "сделай недорогой ремонт", "освежи комнату", "бюджетный ремонт"],
              "premium": ["дизайнерский ремонт", "сделай дорогой ремонт", "премиальный ремонт", "ремонт как в журнале"]}
    level_style = {"euro": "современный светлый", "cosmetic": "", "premium": "классический"}
    area_words = ["{a} м²", "{a} квадратов", "комната {a} метров", "около {a} кв", "{a} кв м", "примерно {a} квадратов", "{a}"]

    def cost_text(r):
        lo, hi = r["total_kgs"]
        ulo, uhi = r["total_usd"]
        return (f"{r['level'].capitalize()} {money(r['area'])} м² под ключ с материалами в Бишкеке обойдётся примерно в "
                f"{money(lo / 1000)}–{money(hi / 1000)} тыс. сом (около ${money(ulo)}–{money(uhi)}). "
                f"Это ориентир по рынку ({money(r['per_m2_kgs'][0])}–{money(r['per_m2_kgs'][1])} сом за м²): точную сумму даст смета подрядчика, "
                "заложите резерв 10–15%.")

    for _ in range(170):
        level = rng.choice(list(levels))
        ask = rng.choice(levels[level])
        style = level_style[level]
        gen_args = {"style": style} if style else {}
        broken = rng.random() < 0.12
        gen = ({"error": "Генерация ремонта выключена: нужна видеокарта и флаг GEODOM_HEAVY_AI=1."} if broken
               else {"image": f"/media/renovations/{rng.getrandbits(40):010x}.png", "note": "картинка сгенерирована"})
        area = rng.choice([9, 12, 14, 16, 18, 20, 22, 25, 30, 45, 60, 75])
        if rng.random() < 0.35:  # площадь названа сразу: картинка и стоимость одним ответом
            text = f"{ask}, комната {area} м²" + PHOTO
            cost = run_tool("renovation_cost", {"area": area, "level": level})[0]
            head = ("Нарисовать ремонт сейчас не получится: генерация выключена на сервере. " if broken else
                    "Готово: так комната может выглядеть после ремонта (картинка сгенерирована нейросетью, это идея, а не проект). ")
            b.add([], text, b.tool_turn([("generate_renovation", gen_args), ("renovation_cost", {"area": area, "level": level})],
                                        [gen, cost], head + cost_text(cost)), "renovation_cost")
            continue
        text = ask + PHOTO
        final = (("Нарисовать ремонт сейчас не получится: генерация выключена на сервере. " if broken else
                  "Готово: так комната может выглядеть после ремонта. Картинка сгенерирована нейросетью и показывает идею, а не проект. ")
                 + "Сколько квадратных метров эта комната? Посчитаю, во сколько обойдётся ремонт.")
        b.add([], text, b.tool_turn([("generate_renovation", gen_args)], [gen], final), "generate_ask_area")
        history = [{"role": "user", "content": text}, {"role": "assistant", "content": final}]
        reply = rng.choice(area_words).format(a=area)
        cost = run_tool("renovation_cost", {"area": area, "level": level})[0]
        b.add(history, reply, b.tool_turn([("renovation_cost", {"area": area, "level": level})], [cost], cost_text(cost)), "renovation_cost")
    for _ in range(90):  # стоимость без фото
        level = rng.choice(list(levels))
        area = rng.choice([30, 40, 45, 50, 55, 60, 70, 80, 100, 120])
        word = {"euro": "евроремонт", "cosmetic": "косметический ремонт", "premium": "дизайнерский ремонт"}[level]
        text = rng.choice([f"сколько стоит {word} квартиры {area} м²", f"{word} на {area} квадратов цена",
                           f"во сколько обойдётся {word} {area} кв", f"бюджет на {word}, квартира {area} метров"])
        cost = run_tool("renovation_cost", {"area": area, "level": level})[0]
        b.add([], text, b.tool_turn([("renovation_cost", {"area": area, "level": level})], [cost], cost_text(cost)), "renovation_cost")
    for text in ["сколько стоит ремонт", "сколько стоит евроремонт", "во сколько обойдётся ремонт", "почём ремонт под ключ",
                 "дорого ли сделать ремонт", "сколько денег нужно на ремонт квартиры"]:
        b.add([], text, [({"role": "assistant", "content": "Назовите площадь в м² и какой ремонт нужен: косметический, евроремонт или дизайнерский. "
                                                           "Посчитаю по рыночным ценам Бишкека."}, [])], "renovation_ask")
    for text in ["сгенерируй мне квартиру с евроремонтом", "нарисуй как будет выглядеть ремонт", "сделай евроремонт моей комнаты",
                 "покажи мою кухню после ремонта", "можешь сгенерить вид квартиры с ремонтом", "визуализируй ремонт в спальне"]:
        b.add([], text, [({"role": "assistant", "content": "Могу: прикрепите фото комнаты кнопкой со скрепкой и напишите, какой ремонт хотите. "
                                                           "Я покажу, как она может выглядеть, и посчитаю стоимость, если скажете площадь."}, [])], "photo_missing")

    # 7а. На фото не жильё: сеть ремонта его не оценивает, честно говорим, что увидели
    scenes = ["снимок экрана компьютера или телефона", "документ или текст", "человек", "машина", "еда", "животное",
              "рисунок или мем", "природа", "улица или дорога", "логотип или картинка"]
    ask_any = ask_photo + ["что это за фото?", "это нормальная квартира?", "что скажешь?", "оцени", "глянь", ""]
    photo_dialogs = []
    for _ in range(220):
        seen = rng.choice(scenes)
        result = {"error": f"На фото не квартира и не дом: похоже, это {seen}. Состояние ремонта определяю только по фото комнат или дома."}
        final = rng.choice([f"Это не фото квартиры или дома: похоже, на снимке {seen}. Пришлите фото комнаты, и я определю состояние ремонта.",
                            f"На фото, судя по всему, {seen}, а не жильё, поэтому оценить ремонт не могу. Нужен снимок комнаты или дома."])
        text = (rng.choice(ask_any) + PHOTO).strip()
        b.add([], text, b.tool_turn([("analyze_photo", {})], [result], final), "photo_not_room")
        photo_dialogs.append((text, final, None))
    for _ in range(160):
        code, conf = rng.choice(vision.CLASSES), rng.randint(42, 97)
        text = rng.choice(ask_photo) + PHOTO
        final = f"Состояние по фото: {vision.LABELS[code]}, уверенность {conf}%."
        b.add([], text, b.tool_turn([("analyze_photo", {})], [{"condition": vision.LABELS[code], "confidence_pct": conf}], final), "photo")
        photo_dialogs.append((text, final, (vision.LABELS[code], conf)))

    # 7б. Уточнения после ответа по фото: отвечаем по уже сказанному, сеть заново не вызываем
    doubt = ["ты уверен?", "а ты вообще понял, что это за фото?", "ты точно понял, что там?", "что на фото?", "почему так решил?",
             "а ты уверен что это квартира?", "как ты это определил?", "серьёзно?", "ты видишь, что на картинке?"]
    for text, final, graded in photo_dialogs:
        history = [{"role": "user", "content": text}, {"role": "assistant", "content": final}]
        if graded is None:
            answer = rng.choice(["Да: на этом снимке не жильё, поэтому состояние ремонта я не оценивал. Пришлите фото комнаты или дома.",
                                 "Нейросеть увидела, что это не квартира и не дом, и оценивать ремонт не стала. С фото комнаты всё получится."])
        else:
            label, conf = graded
            sure = ("уверенность невысокая, поэтому лучше прислать ещё снимки других комнат" if conf < 60
                    else "но это вывод по одному снимку")
            answer = rng.choice([f"Нейросеть сначала проверила, что на фото жильё, затем выбрала одно из четырёх состояний: черновая, среднее, хорошее или евро. "
                                 f"Здесь вышло «{label}» с уверенностью {conf}%, {sure}.",
                                 f"Я не описываю фото целиком: моя сеть определяет только состояние ремонта. Для этого снимка — «{label}», {conf}%; {sure}."])
        b.add(history, rng.choice(doubt), [({"role": "assistant", "content": answer}, [])], "photo_followup")

    # 7в. Переспрос «о чём ты?» — поясняем свой прошлый ответ, а не повторяем его
    unclear = ["на что ты отвечаешь?", "о чём ты?", "что ты имеешь в виду?", "не понял", "я не это спрашивал", "это ответ на что?"]
    for text, final, graded in photo_dialogs[:120]:
        history = [{"role": "user", "content": text}, {"role": "assistant", "content": final}]
        answer = ("Я ответил на ваше фото: " + final[0].lower() + final[1:] + " Если вопрос был о другом, напишите его словами."
                  ).replace("..", ".")
        b.add(history, rng.choice(unclear), [({"role": "assistant", "content": answer}, [])], "clarify")

    # 8. Без инструментов: приветствие, сброс, не по теме
    intro = ("Здравствуйте! Я GeoDom AI: ищу квартиры и дома в базе, оцениваю цену своей моделью, рассказываю о ценах по районам "
             "и смотрю ремонт по фото. Что ищете?")
    for r in by_intent["greeting"]:
        thanks = "спасиб" in r["text"] or "благодар" in r["text"]
        b.add([], r["text"], [({"role": "assistant", "content": "Пожалуйста! Если нужно, уточню поиск или оценю вариант." if thanks else intro}, [])], "greeting")
    for r in by_intent["reset"]:
        b.add([], r["text"], [({"role": "assistant", "content": "Хорошо, начнём сначала. Что ищете: купить или снять, сколько комнат, район и бюджет?"}, [])], "reset")
    refuse = ["Я помогаю только с недвижимостью Бишкека: поиск, оценка цены, цены районов и ремонт по фото. Спросите, например, «двушка в Джале до 90 тысяч».",
              "С этим не подскажу: я помощник по недвижимости. Могу найти квартиру, оценить цену или показать цены по району.",
              "Это вне моей темы. Я отвечаю про квартиры и дома в Бишкеке: что ищете?"]
    for r in by_intent["off_topic"]:
        b.add([], r["text"], [({"role": "assistant", "content": rng.choice(refuse)}, [])], "off_topic")
    for r in by_intent["off_topic"][:200]:  # не по теме посреди разговора: тоже отказ, без инструментов
        text, final, _ = rng.choice(photo_dialogs)
        b.add([{"role": "user", "content": text}, {"role": "assistant", "content": final}], r["text"],
              [({"role": "assistant", "content": rng.choice(refuse)}, [])], "off_topic")
    for text in ["ты человек?", "кто ты", "ты chatgpt?", "откуда у тебя данные"]:
        b.add([], text, [({"role": "assistant", "content": "Я GeoDom AI, программа на открытой модели, которая работает на этом компьютере. "
                                                           "Объявления и оценки беру из базы GeoDom и её моделей, а не придумываю."}, [])], "about")

    # 9. Немного английского
    for _ in range(120):
        district, rooms = rng.choice(districts()[:12]), rng.choice([1, 2, 3])
        budget = rng.choice([50, 60, 70, 80, 90, 100, 120])
        text = rng.choice([f"Looking to buy a {rooms}-room apartment in {district} under {budget}k",
                           f"Find me a {rooms} room flat in {district} up to ${budget}000",
                           f"any {rooms}-bedroom apartments for sale in {district} below {budget} thousand dollars?"])
        b.search_once(text, {"deal": "sale", "property_type": "apartment", "rooms": rooms, "district": district,
                             "price_max": budget * 1000}, kind="english", english=True)
    for _ in range(60):
        district, area = rng.choice(districts()[:12]), rng.choice([45, 55, 65, 75, 90])
        text = rng.choice([f"How much is a {area} m2 apartment in {district}?", f"Estimate a {area} sq m flat in {district}"])
        args = {"area": area, "deal": "sale", "property_type": "apartment", "district": district}
        result, _ = run_tool("estimate_price", args)
        b.add([], text, b.tool_turn([("estimate_price", args)], [result], estimate_text(result, rng, english=True)), "english")
    b.add([], "hello", [({"role": "assistant", "content": "Hello! I am GeoDom AI. I search Bishkek listings, estimate prices with my own model "
                                                          "and show district prices. What are you looking for?"}, [])], "english")
    rng.shuffle(b.rows)
    return b.rows


def eval_rows():
    """Проверка на рукописных репликах phrases.jsonl: их нет в обучении. Ожидаемый инструмент и ключевые параметры."""
    want = {"search": "search_listings", "district_price": "market_stats", "forecast": "market_stats",
            "greeting": None, "off_topic": None, "reset": None}
    out = []
    for r in corpus.read_phrases():
        if r["intent"] not in want:
            continue
        expected = {}
        if r["intent"] == "search":
            args = search_args(r["slots"])
            if not args:
                continue
            expected = {k: args[k] for k in ("deal", "rooms", "district", "price_max", "property_type") if k in args}
        elif want[r["intent"]]:
            if r["slots"].get("district"):
                expected["district"] = r["slots"]["district"][0]
        out.append({"text": r["text"], "intent": r["intent"], "tool": want[r["intent"]], "args": expected})
    return out
