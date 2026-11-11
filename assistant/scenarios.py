"""30 сценариев проверки чата: первые 10 из раздела 16 ТЗ, остальные — вариации по разделу 11.

turns: реплики пользователя. check: условия подходящего варианта, сверяются с базой независимо от разбора; есть check — поиск уместен.
check_from: с какой реплики считать показанные варианты. says: {номер реплики: регулярка по ответу}. intents: {номер: намерение}.
one_question: номера реплик, где ответ содержит ровно один вопрос. Особые проверки: reject (отказ не показывается снова),
relax (при отсутствии вариантов названо настоящее число), more (следующая страница другая).
"""
import re

from realty import geo
from realty.models import Property
from realty.normalize import _tables

from . import dialog

SCENARIOS = [
    # раздел 16
    {"name": "все условия одной фразой", "turns": ["Куплю трёшку в Джале до 120 тысяч"],
     "check": {"deal": "sale", "rooms": [3], "district": ["Джал"], "price_max": 120000}},
    {"name": "условия по частям", "turns": ["Хочу квартиру", "Покупка", "до 90 тысяч", "двушка", "в центре"],
     "check": {"deal": "sale", "ptype": "apartment", "rooms": [2], "district": ["Центр"], "price_max": 90000}, "check_from": 4},
    {"name": "сокращения и опечатки", "turns": ["2к кв юг2 аренда 400"],
     "check": {"deal": "rent", "rooms": [2], "district": ["Юг-2"], "price_max": 400}},
    {"name": "изменение условий", "turns": ["Куплю двушку в Асанбае до 80 тысяч", "а если до 150 тысяч?"],
     "check": {"deal": "sale", "rooms": [2], "district": ["Асанбай"], "price_max": 150000, "price_over": 0}, "check_from": 1},
    {"name": "отказ с причиной", "turns": ["Куплю двушку в центре до 150 тысяч", "этаж низкий"], "reject": 1,
     "check": {"deal": "sale", "rooms": [2], "district": ["Центр"], "price_max": 150000}, "says": {1: "этаж от|не первый"}, "check_from": 1},
    {"name": "нет вариантов, предложить ослабить", "turns": ["Куплю трёшку в Джале до 5 тысяч", "да"], "relax": 0,
     "check": {"deal": "sale", "rooms": [3], "district": ["Джал"]}, "check_from": 1, "says": {0: "сужает"}},
    {"name": "вопрос вне темы", "turns": ["какая завтра погода"], "intents": {0: "off_topic"}, "says": {0: "только с подбором"}},
    {"name": "выгодна ли цена", "turns": ["Куплю двушку в центре до 150 тысяч", "выгодна ли цена 95 тысяч за эту квартиру"],
     "intents": {1: "estimate"}, "says": {1: "[Оо]ценк"}, "check": {"deal": "sale", "rooms": [2], "district": ["Центр"], "price_max": 150000}},
    {"name": "прогноз по району", "turns": ["какой прогноз по Джалу на 3 месяца"], "intents": {0: "forecast"}, "says": {0: "рогноз"}},
    {"name": "сброс и новый поиск", "turns": ["Куплю двушку в центре до 100 тысяч", "начнём сначала", "сниму однушку до 800 долларов"],
     "intents": {1: "reset"}, "check": {"deal": "rent", "rooms": [1], "price_max": 800}, "check_from": 2},
    # раздел 11
    {"name": "пример из ТЗ", "turns": ["Хочу двушку в центре до ста тысяч, не на первом этаже", "Покупка. Ремонт чтобы был нормальный"],
     "one_question": [0], "check": {"deal": "sale", "rooms": [2], "district": ["Центр"], "price_max": 100000, "not_first": True}, "check_from": 1},
    {"name": "по одному вопросу", "turns": ["ищу жильё", "покупка", "до 100 тысяч"], "one_question": [0, 1],
     "check": {"deal": "sale", "price_max": 100000}, "check_from": 2},
    {"name": "больше 30 вариантов", "turns": ["Куплю квартиру до 300 тысяч"], "says": {0: "\\?"},
     "check": {"deal": "sale", "ptype": "apartment", "price_max": 300000}},
    {"name": "полтора миллиона словами", "turns": ["Куплю квартиру за полтора миллиона в центре"],
     "check": {"deal": "sale", "ptype": "apartment", "district": ["Центр"], "price_max": 1500000}},
    {"name": "сумма 100к", "turns": ["однушка 100к покупка"], "check": {"deal": "sale", "rooms": [1], "price_max": 100000}},
    {"name": "аренда в долларах", "turns": ["сниму двушку до 1000 долларов в центре"],
     "check": {"deal": "rent", "rooms": [2], "district": ["Центр"], "price_max": 1000}},
    {"name": "аренда в сомах", "turns": ["аренда однокомнатная до 80 тысяч сом"], "check": {"deal": "rent", "rooms": [1], "price_max_kgs": 80000}},
    {"name": "район в разговорной форме и материал", "turns": ["куплю двушку на джале до 100к, кирпич"],
     "check": {"deal": "sale", "rooms": [2], "district": ["Джал"], "price_max": 100000}},
    {"name": "ориентир", "turns": ["куплю квартиру возле Вефы до 150 тысяч"], "check": {"deal": "sale", "price_max": 150000, "near": "Вефа"}},
    {"name": "этаж не первый и не последний", "turns": ["трёшка, не первый и не последний этаж, до 200 тысяч, купить"],
     "check": {"deal": "sale", "rooms": [3], "price_max": 200000, "not_first": True, "not_last": True}},
    {"name": "евроремонт в районе", "turns": ["куплю квартиру с евроремонтом до 150 тысяч в Золотом квадрате"],
     "check": {"deal": "sale", "district": ["Золотой квадрат"], "price_max": 150000, "condition": ["euro"]}},
    {"name": "материал", "turns": ["куплю однушку монолит до 90 тысяч"], "check": {"deal": "sale", "rooms": [1], "price_max": 90000, "material": ["monolith"]}},
    {"name": "площадь", "turns": ["куплю квартиру от 80 метров до 200 тысяч"], "check": {"deal": "sale", "price_max": 200000, "area_min": 80}},
    {"name": "покупка дома", "turns": ["куплю дом до 300 тысяч"], "check": {"deal": "sale", "ptype": "house", "price_max": 300000}},
    {"name": "аренда дома", "turns": ["сниму дом до 1500 долларов"], "check": {"deal": "rent", "ptype": "house", "price_max": 1500}},
    {"name": "цена района", "turns": ["сколько стоит квадрат в центре"], "intents": {0: "district_price"}, "says": {0: "медиана|мало данных|данных нет"}},
    {"name": "сравнение вариантов", "turns": ["Куплю двушку в центре до 150 тысяч", "сравни первый и второй"], "intents": {1: "compare"}, "says": {1: "Дешевле за метр"},
     "check": {"deal": "sale", "rooms": [2], "district": ["Центр"], "price_max": 150000}},
    {"name": "вариант нравится", "turns": ["Куплю двушку в Асанбае до 100 тысяч", "первый нравится"], "intents": {1: "reaction"}, "says": {1: "Отметил"},
     "check": {"deal": "sale", "rooms": [2], "district": ["Асанбай"], "price_max": 100000}},
    {"name": "опечатки в словах", "turns": ["куплю кваритру в цетре до 80 тысч"], "check": {"deal": "sale", "ptype": "apartment", "district": ["Центр"], "price_max": 80000}},
    {"name": "показать ещё", "turns": ["Куплю квартиру до 150 тысяч", "покажи ещё"], "more": 1, "check": {"deal": "sale", "ptype": "apartment", "price_max": 150000}},
]
SUCCESS_MIN = 3


def suitable(row, check):
    """Подходит ли объявление условиям сценария: сверка с базой, а не с тем, что понял разбор."""
    if row.deal_type != check["deal"]:
        return False
    if check.get("ptype") and row.property_type != check["ptype"]:
        return False
    if check.get("rooms") and row.rooms not in check["rooms"]:
        return False
    if check.get("district") and row.district not in check["district"]:
        return False
    if check.get("price_max") and row.price_usd > check["price_max"]:
        return False
    if check.get("price_max_kgs") and row.price_usd * dialog._rate() > check["price_max_kgs"]:
        return False
    if check.get("not_first") and row.floor == 1:
        return False
    if check.get("not_last") and row.floor is not None and row.floor == row.floors_total:
        return False
    if check.get("condition") and row.condition not in check["condition"]:
        return False
    if check.get("material") and row.material not in check["material"]:
        return False
    if check.get("area_min") and row.area < check["area_min"]:
        return False
    if check.get("near"):
        mark = _tables().landmarks[check["near"]]
        if geo.distance_m(row.lat, row.lng, mark["lat"], mark["lng"]) > 2500:
            return False
    return True


def run_one(scenario):
    """Прогон без записи в базу. Возвращает итог сценария: успех, номер реплики первого подходящего варианта, ошибки."""
    state, errors, replies = dialog.new_state(), [], []
    check, start = scenario.get("check"), scenario.get("check_from", 0)
    found, first_good, not_understood = set(), None, 0
    for index, text in enumerate(scenario["turns"]):
        before = list(state.get("last", []))
        reply = dialog.respond(state, text)
        replies.append(reply)
        not_understood += not reply["understood"]
        if scenario.get("intents", {}).get(index) not in (None, reply["intent"]):
            errors.append(f"реплика {index + 1}: намерение {reply['intent']}, ожидалось {scenario['intents'][index]}")
        pattern = scenario.get("says", {}).get(index)
        if pattern and not re.search(pattern, reply["text"]):
            errors.append(f"реплика {index + 1}: в ответе нет «{pattern}»: {reply['text'][:90]}")
        if index in scenario.get("one_question", ()) and reply["text"].count("?") != 1:
            errors.append(f"реплика {index + 1}: вопросов {reply['text'].count('?')}, нужен один")
        if scenario.get("reject") == index:
            rejected = before[0] if before else None
            if rejected is None:
                errors.append("нечего было отвергать: на прошлой реплике нет вариантов")
            elif rejected in state["last"] or rejected in reply["shown_ids"]:
                errors.append("отвергнутый вариант показан снова")
        if scenario.get("more") == index and set(reply["shown_ids"]) & set(before):
            errors.append("следующая страница повторяет прежние варианты")
        if scenario.get("relax") == index:
            offer = reply.get("offer")
            if not offer or not offer.get("count"):
                errors.append("нет предложения ослабить условие с числом вариантов")
            else:
                promised = offer["count"]
                probe = {**state, "cond": dict(state["cond"]), "budget_any": state.get("budget_any")}
                if offer.get("price_max"):
                    probe["cond"].update(price_max=offer["price_max"], currency="usd")
                else:
                    for group in offer["groups"]:
                        for key in dialog.GROUP_KEYS[group]:
                            probe["cond"].pop(key, None)
                real = dialog.hard_qs(probe).count()
                if real != promised:
                    errors.append(f"обещано {promised} вариантов, по запросу {real}")
        if check and index >= start and reply["shown_ids"]:
            rows = Property.objects.filter(pk__in=reply["shown_ids"])
            good = {r.pk for r in rows if suitable(r, check)}
            if good and first_good is None:
                first_good = index + 1
            found |= good
    if check and len(found) < SUCCESS_MIN:
        errors.append(f"подходящих вариантов {len(found)}, нужно не меньше {SUCCESS_MIN}")
    return {"name": scenario["name"], "search": bool(check), "success": not errors, "suitable": len(found) if check else None, "first_good": first_good,
            "turns": len(scenario["turns"]), "not_understood": not_understood, "errors": errors}


def run_all():
    results = [run_one(s) for s in SCENARIOS]
    searches = [r for r in results if r["search"]]
    reached = [r["first_good"] for r in searches if r["first_good"]]
    turns = sum(r["turns"] for r in results)
    return {"scenarios": len(results), "success": 100 * sum(r["success"] for r in results) / len(results),
            "search_scenarios": len(searches), "search_success": 100 * sum(r["success"] for r in searches) / len(searches),
            "turns_to_first_option": sum(reached) / len(reached) if reached else None, "search_reached": len(reached),
            "not_understood_share": 100 * sum(r["not_understood"] for r in results) / turns, "turns": turns}, results
