"""Корпус реплик: шаблоны из настоящих районов и чисел, реплики вручную (phrases.jsonl), деление и метрики."""
import json
import random
from collections import defaultdict
from pathlib import Path

from realty.normalize import DISTRICTS, LANDMARKS

from . import nlu

PHRASES = Path(__file__).with_name("phrases.jsonl")
HUMAN_SOURCES = ("handwritten_dev", "people")  # людей пока нет: заказчик дописывает их в phrases.jsonl с source=people
SEED = 42

_LOC = {"Золотой квадрат": "Золотом квадрате", "Рабочий городок": "Рабочем городке", "Южная Магистраль": "Южной Магистрали",
        "Молодая Гвардия": "Молодой Гвардии", "Ак-Орго": "Ак-Орго", "Юг-2": "Юге-2", "Восток-5": "Востоке-5",
        "Аламедин-1": "Аламедине", "Асанбай": "Асанбае", "Дордой": "Дордое"}
_ON = ("Джал", "Асанбай", "Юг-2", "Восток-5", "Кок-Жар", "Кара-Жыгач", "Южная Магистраль", "Молодая Гвардия", "Рабочий городок")
_ROOMS = [("однушка", "1", True), ("однушку", "1", True), ("однокомнатную", "1", True), ("1-комн.", "1", False), ("1к", "1", False),
          ("студию", "1", True), ("двушку", "2", True), ("двушка", "2", True), ("двухкомнатную", "2", True), ("2-комн", "2", False),
          ("2к", "2", False), ("2 комнаты", "2", False), ("2-х комнатную", "2", True), ("трёшку", "3", True), ("трешка", "3", True),
          ("трёхкомнатную", "3", True), ("3к", "3", False), ("3 комнаты", "3", False), ("3-комн.", "3", False), ("четырёхкомнатную", "4", True)]
_SALE = ["куплю", "покупка", "хочу купить", "купить", "на покупку", "покупаю", "приобрести"]
_RENT = ["сниму", "аренда", "хочу снять", "снять", "в аренду", "арендовать", "снимем"]
_TYPES = [("квартиру", "apartment"), ("квартира", "apartment"), ("кв", "apartment"), ("дом", "house"), ("частный дом", "house"),
          ("офис", "commercial"), ("помещение", "commercial")]
_FLOORS = [("не первый этаж", {"not_first": True}), ("не на первом этаже", {"not_first": True}), ("кроме первого", {"not_first": True}),
           ("не последний этаж", {"not_last": True}), ("не на последнем", {"not_last": True}),
           ("не первый и не последний", {"not_first": True, "not_last": True}), ("выше третьего этажа", {"floor_min": 4}),
           ("не выше пятого этажа", {"floor_max": 5}), ("от 2 до 6 этажа", {"floor_min": 2, "floor_max": 6}),
           ("на 4 этаже", {"floor_min": 4, "floor_max": 4})]
_CONDITIONS = [("евроремонт", ["euro"]), ("с евро", ["euro"]), ("евро", ["euro"]), ("хороший ремонт", ["euro", "good"]),
               ("с ремонтом", ["euro", "good"]), ("нормальный ремонт", ["euro", "good"]), ("средний ремонт", ["average"]),
               ("псо", ["pso"]), ("под самоотделку", ["pso"]), ("без ремонта", ["pso"])]
_MATERIALS = [("кирпич", ["brick"]), ("кирпичный", ["brick"]), ("из кирпича", ["brick"]), ("панель", ["panel"]), ("панельный", ["panel"]),
              ("монолит", ["monolith"]), ("монолитный", ["monolith"]), ("не панель", ["block", "brick", "monolith", "other"])]
_CONDITIONS = [(t, {"condition": sorted(v)}) for t, v in _CONDITIONS]
_MATERIALS = [(t, {"material": sorted(v)}) for t, v in _MATERIALS]
_OFF_TOPIC = """какая погода сегодня|расскажи шутку|как сварить борщ|кто победил на выборах|посоветуй книгу|сколько времени|как дела у тебя|
где купить телефон|какая машина лучше|решить задачу по математике|переведи текст|как похудеть|сколько лет земле|посоветуй сериал|ты робот|
где находится аптека|напиши стих|как выучить английский|во сколько закрывается банк|где заказать пиццу|курс евро на сегодня|какой сегодня праздник|
напиши сочинение|посоветуй врача|как настроить вайфай|кто такой манас|где отдохнуть летом|сколько стоит айфон|купить ноутбук|продам машину|
ищу няню|куплю велосипед|как доехать до оша|расписание автобусов|какой фильм посмотреть|новости спорта|сколько калорий в яблоке|как открыть счёт в банке|
помоги с домашкой|какая столица франции|нужен сантехник|ремонт холодильников|вакансии в бишкеке|сними клип|где купить цветы|как получить визу""".replace("\n", "").split("|")
_OFF_TOPIC += [f"{start} {thing}" for start in ("какая", "сколько", "где", "как", "какой", "что с") for thing in
               ("погода", "зарплата", "пенсия", "пробки", "кредит", "автобус", "футбол", "работа", "школа", "кафе", "врач", "билет", "еда", "музыка", "собака")]
_RESET = ["сброс", "начнём сначала", "начать заново", "забудь всё", "сбрось условия", "очисти условия", "новый поиск", "другой поиск",
          "всё сначала", "давай заново", "отмени всё", "сначала", "новый подбор", "удали условия", "сбросить фильтры"]
_GREET = ["привет", "здравствуйте", "добрый день", "добрый вечер", "доброе утро", "салам", "здрасьте", "приветствую", "спасибо", "благодарю",
          "пока", "до свидания", "что ты умеешь", "кто ты", "как тобой пользоваться", "помощь", "что умеешь", "ты кто"]
_REASONS = [("этаж низкий", "floor_low"), ("низкий этаж", "floor_low"), ("этаж слишком низкий", "floor_low"), ("высокий этаж", "floor_high"),
            ("этаж высокий", "floor_high"), ("дорого", "price_high"), ("слишком дорого", "price_high"), ("дороговато", "price_high"),
            ("маленькая", "area_small"), ("маленькая площадь", "area_small"), ("тесно", "area_small"), ("слишком большая", "area_big"),
            ("ремонт плохой", "condition_bad"), ("плохой ремонт", "condition_bad"), ("район не нравится", "location_bad"),
            ("далеко", "location_bad"), ("плохой район", "location_bad"), ("материал не подходит", "material_bad"),
            ("не хочу панель", "material_bad")]
_ORD = [("первый", 1), ("первая", 1), ("второй", 2), ("вторая", 2), ("третий", 3), ("третья", 3), ("четвёртый", 4), ("пятый", 5)]


def _place(rng):
    if rng.random() < 0.1:
        name = rng.choice([n for n, d in LANDMARKS.items() if d.get("lat")])
        alias = rng.choice([a for a in LANDMARKS[name]["aliases"]] + [name])
        return f"{rng.choice(['возле', 'рядом с', 'около', 'у'])} {alias}", {"landmark": name}
    name = rng.choice(list(DISTRICTS))
    loc = name if "мкр" in name else _LOC.get(name, name + "е")
    forms = [f"{'на' if name in _ON else 'в'} {loc}", name.lower(), name, f"{'на' if name in _ON else 'в'} {loc.lower()}"]
    return rng.choice(forms), {"district": [name]}


def _money(rng, deal):
    """Сумма и её разметка: все написания из раздела 16 плюс настоящие диапазоны рынка."""
    if deal == "rent":
        value = rng.choice([300, 350, 400, 450, 500, 600, 700, 800, 1000, 1200, 1500])
        form, cur = rng.choice([("{v}", None), ("{v}$", "usd"), ("{v} долларов", "usd"), ("{v} баксов", "usd")])
        if rng.random() < 0.2:
            value = rng.choice([20, 25, 30, 40, 50, 60]) * 1000
            form, cur = rng.choice([("{v} сом", "kgs"), ("{v} сомов", "kgs")])
        return form.format(v=value), value, cur
    thousands = rng.choice([40, 45, 50, 55, 60, 70, 75, 80, 85, 90, 95, 100, 110, 120, 130, 150, 180, 200, 250, 300])
    words = {100: "сто", 200: "двести", 300: "триста", 50: "пятьдесят", 80: "восемьдесят", 120: "сто двадцать", 150: "сто пятьдесят"}
    forms = [(f"{thousands} тысяч", None), (f"{thousands}к", None), (f"{thousands} тыс", None), (f"{thousands}000", None), (f"{thousands} 000", None),
             (f"{thousands}000$", "usd"), (f"{thousands} тысяч долларов", "usd"), (f"{thousands}k", None)]
    if thousands in words:
        forms += [(f"{words[thousands]} тысяч", None)] * 3
    form, cur = rng.choice(forms)
    return form, thousands * 1000, cur


def _budget(rng, deal):
    form, value, cur = _money(rng, deal)
    kind = rng.random()
    if kind < 0.72:
        slots = {"price_max": value}
        text = f"{rng.choice(['до', 'до', 'не дороже', 'максимум', 'бюджет', 'за', 'в пределах', 'не больше'])} {form}"
    elif kind < 0.86:
        low = int(value * 0.7)
        slots = {"price_min": low, "price_max": value}
        text = f"от {low} до {form}"
    else:
        slots = {"price_min": value}
        text = f"{rng.choice(['от', 'не дешевле', 'от'])} {form}"
    if cur:
        slots["currency"] = cur
    return text, slots


def _area(rng):
    value = rng.choice([35, 40, 45, 50, 55, 60, 65, 70, 80, 90, 100, 120])
    return rng.choice([(f"от {value} метров", {"area_min": value}), (f"от {value} квадратов", {"area_min": value}),
                       (f"не меньше {value} м2", {"area_min": value}), (f"до {value} кв м", {"area_max": value}),
                       (f"{value} квадратов", {"area_min": value - 10, "area_max": value + 10}),
                       (f"площадь от {value}", {"area_min": value})])


def _object(rng):
    roll = rng.random()
    if roll < 0.7:
        text, rooms, apartment = rng.choice(_ROOMS)
        slots = {"rooms": [rooms]}
        if apartment:
            slots["ptype"] = "apartment"
        if not apartment and rng.random() < 0.3:
            text, slots["ptype"] = f"{text} кв", "apartment"
        return text, slots
    text, ptype = rng.choice(_TYPES)
    return text, {"ptype": ptype}


def _typo(text, rng):
    """Одна опечатка в длинном слове: пропуск или перестановка букв. Разметка от неё не меняется."""
    words = text.split()
    long_words = [i for i, w in enumerate(words) if len(w) >= 6 and w.isalpha()]
    if not long_words:
        return text
    i = rng.choice(long_words)
    word, at = words[i], rng.randrange(1, len(words[i]) - 2)
    words[i] = word[:at] + word[at + 1] + word[at] + word[at + 2:] if rng.random() < 0.5 else word[:at] + word[at + 1:]
    return " ".join(words)


def _search(rng):
    slots, parts = {}, []
    deal = rng.choice(["sale", "sale", "rent", None])
    if deal:
        slots["deal"] = deal
        parts.append(rng.choice(_SALE if deal == "sale" else _RENT))
    for maker, chance in ((lambda: _object(rng), 0.85), (lambda: _place(rng), 0.6), (lambda: _budget(rng, deal or "sale"), 0.65),
                          (lambda: rng.choice(_FLOORS), 0.2), (lambda: rng.choice(_CONDITIONS), 0.2),
                          (lambda: rng.choice(_MATERIALS), 0.15), (lambda: _area(rng), 0.12)):
        if rng.random() < chance:
            text, part = maker()
            parts.append(text)
            for k, v in part.items():
                slots.setdefault(k, v)
    if not slots:
        return None
    head = parts[:1] if deal else []
    tail = parts[1:] if deal else parts
    if rng.random() < 0.3:
        rng.shuffle(tail)
    text = " ".join(head + tail)
    if not deal or rng.random() < 0.3:
        text = f"{rng.choice(['ищу', 'нужна', 'хочу', 'подбери', 'покажи', 'интересует', 'мне нужна', 'ищем'])} {text}"
    return text, "search", slots


def _refine(rng):
    roll = rng.random()
    if roll < 0.12:
        deal = rng.choice(["sale", "rent"])
        return rng.choice(_SALE if deal == "sale" else _RENT), "refine", {"deal": deal}
    if roll < 0.18:
        return rng.choice(["любой", "не важно", "без разницы", "всё равно", "неважно", "не принципиально"]), "refine", {"any": True}
    if roll < 0.24:
        return rng.choice(["покажи ещё", "ещё", "следующие", "дальше", "другие варианты", "давай ещё"]), "refine", {"more": True}
    if roll < 0.3:
        word, value = rng.choice([("да", "yes"), ("давай", "yes"), ("хорошо", "yes"), ("конечно", "yes"), ("нет", "no"), ("не надо", "no"), ("не нужно", "no")])
        return word, "refine", {"confirm": value}
    makers = [lambda: _budget(rng, rng.choice(["sale", "rent"])), lambda: _place(rng), lambda: rng.choice(_FLOORS),
              lambda: rng.choice(_CONDITIONS), lambda: rng.choice(_MATERIALS), lambda: _area(rng), lambda: _object(rng)]
    text, slots = rng.choice(makers)()
    if rng.random() < 0.2:
        more, part = rng.choice(makers)()
        if not part.keys() & slots.keys():
            text, slots = f"{text} и {more}", {**slots, **part}
    return f"{rng.choice(['', '', '', 'а если', 'тогда', 'лучше', 'давай', 'можно', 'пусть будет', 'а', 'нет,', 'ладно,'])} {text}".strip(), "refine", slots


def _district_price(rng):
    place, slots = _place(rng)
    if "landmark" in slots:
        place, slots = "в центре", {"district": ["Центр"]}
    obj = rng.choice([("квартира", {"ptype": "apartment"}), ("двушка", {"rooms": ["2"], "ptype": "apartment"}),
                      ("однушка", {"rooms": ["1"], "ptype": "apartment"}), ("трёшка", {"rooms": ["3"], "ptype": "apartment"}), ("дом", {"ptype": "house"})])
    objs = rng.choice([("квартиры", {"ptype": "apartment"}), ("двушки", {"rooms": ["2"], "ptype": "apartment"}), ("дома", {"ptype": "house"})])
    text, extra = rng.choice([(f"сколько стоит {obj[0]} {place}", obj[1]), (f"сколько стоят {objs[0]} {place}", objs[1]), (f"почём {obj[0]} {place}", obj[1]),
                              (f"какая цена за метр {place}", {}), (f"цена квадрата {place}", {}), (f"средняя цена {place}", {}),
                              (f"какие цены {place}", {}), (f"почём квадрат {place}", {}), (f"какая средняя стоимость жилья {place}", {}),
                              (f"сколько в среднем просят за {obj[0]} {place}", obj[1]), (f"какие цены на аренду {place}", {"deal": "rent"}),
                              (f"сколько стоит снять {obj[0]} {place}", {**obj[1], "deal": "rent"})])
    return text, "district_price", {**slots, **extra}


def _forecast(rng):
    place, slots = _place(rng)
    if "landmark" in slots or rng.random() < 0.25:
        place, slots = "", {}
    when, horizon = rng.choice([("через 3 месяца", {"horizon": 3}), ("через полгода", {"horizon": 6}), ("в следующем месяце", {"horizon": 1}),
                                ("на 6 месяцев", {"horizon": 6}), ("", {}), ("", {})])
    text = rng.choice([f"что будет с ценами {place} {when}", f"прогноз цен {place} {when}", f"вырастут ли цены {place} {when}",
                       f"прогноз {place} {when}", f"подорожает ли жильё {place} {when}", f"упадут ли цены {place} {when}",
                       f"стоит ли ждать снижения цен {place}", f"куда пойдут цены {place} {when}", f"какой прогноз {place} {when}"])
    if "снижения" in text:
        horizon = {}
    return " ".join(text.split()), "forecast", {**slots, **horizon}


def _estimate(rng):
    form, value, cur = _money(rng, "sale")
    if rng.random() < 0.5:
        text = rng.choice([f"выгодна ли цена {form} за эту квартиру", f"{form} за эту нормально", f"стоит ли брать за {form}",
                           f"{form} это дорого для этого варианта", f"нормальная цена {form}", f"можно ли сторговать до {form}"])
        slots = {"price": value}
        if cur:
            slots["currency"] = cur
        if "квартиру" in text:
            slots["ptype"] = "apartment"
        return text, "estimate", slots
    word, n = rng.choice(_ORD)
    text, slots = rng.choice([("это нормальная цена", {}), ("цена адекватная", {}), ("не переплачу ли я", {}), ("это выгодно", {}),
                       ("цена завышена", {}), ("сколько реально стоит этот вариант", {}), ("оцени этот вариант", {}),
                       (f"{word} вариант по адекватной цене", {"ordinal": [n]}), (f"оцени {word} вариант", {"ordinal": [n]}),
                       (f"{word} выгодно ли", {"ordinal": [n]}), ("дешевле рынка или нет", {}), ("какая оценка у этого варианта", {})])
    return text, "estimate", slots


def _compare(rng):
    a, b = rng.sample(range(1, 6), 2)
    words = {1: "первый", 2: "второй", 3: "третий", 4: "четвёртый", 5: "пятый"}
    p, q = rng.sample(list(DISTRICTS)[:12], 2)
    table = [(f"сравни {words[a]} и {words[b]}", {"ordinal": [a, b]}), (f"чем {words[a]} лучше", {"ordinal": [a]}), (f"сравни {a} и {b}", {"ordinal": [a, b]}),
             (f"разница между {a} и {b} вариантом", {"ordinal": [a, b]}), ("сравни варианты", {}), ("какой из них лучше", {}), ("какой вариант выгоднее", {}),
             ("что лучше взять из этих", {}), (f"сравни районы {p} и {q}", {"district": sorted([p, q])}), (f"где дешевле {p} или {q}", {"district": sorted([p, q])}),
             ("сравнение вариантов", {}), ("какой дешевле за метр", {}), (f"{words[a]} или {words[b]}", {"ordinal": [a, b]})]
    text, slots = rng.choice(table)
    return text, "compare", slots


def _reaction(rng):
    word, n = rng.choice(_ORD)
    roll = rng.random()
    if roll < 0.3:
        text = rng.choice(["нравится", "подходит", "беру", "вот этот нравится", "это подходит", "хороший вариант", "отлично"])
        return text, "reaction", {"reaction": "like"}
    if roll < 0.45:
        return f"{word} {rng.choice(['нравится', 'подходит'])}", "reaction", {"reaction": "like", "ordinal": [n]}
    if roll < 0.6:
        return rng.choice(["не подходит", "не нравится", "убери этот", "мимо", "это не то"]), "reaction", {"reaction": "dislike"}
    text, reason = rng.choice(_REASONS)
    slots = {"reaction": "dislike", "reason": reason}
    if roll < 0.8:
        slots["ordinal"] = [n]
        return f"{word} {text}", "reaction", slots
    return rng.choice([text, f"не подходит {text}", f"не подходит, {text}"]), "reaction", slots


def _simple(rng, items, intent):
    text = rng.choice(items)
    if intent == "off_topic" and rng.random() < 0.4:
        text = f"{rng.choice(['подскажи', 'скажи', 'слушай', 'а', 'можешь сказать', 'вопрос'])} {text}"
    if intent == "greeting" and rng.random() < 0.3:
        text = f"{text} {rng.choice(_GREET)}"
    if intent == "reset" and rng.random() < 0.3:
        text = f"{rng.choice(['нет', 'стоп', 'так', 'ладно', 'пожалуйста'])} {text}"
    return text, intent, {}


def generate(n=3400, seed=SEED):
    """Шаблонные реплики (не менее 3000 уникальных при n по умолчанию): text, intent, slots, source=template."""
    rng = random.Random(seed)
    share = [(_search, 0.36), (_refine, 0.27), (_district_price, 0.09), (_forecast, 0.07), (_estimate, 0.06), (_compare, 0.04), (_reaction, 0.07),
             (lambda r: _simple(r, _GREET, "greeting"), 0.015), (lambda r: _simple(r, _RESET, "reset"), 0.015), (lambda r: _simple(r, _OFF_TOPIC, "off_topic"), 0.07)]
    makers, weights = zip(*share)
    rows, seen = [], set()
    attempts = 0
    while len(rows) < n and attempts < n * 50:
        attempts += 1
        made = rng.choices(makers, weights)[0](rng)
        if not made:
            continue
        text, intent, slots = made[:3]
        if rng.random() < 0.08 and intent in ("search", "refine", "district_price", "forecast"):
            text = _typo(text, rng)
        key = nlu.clean(text)
        if key not in seen:
            seen.add(key)
            rows.append({"text": text, "intent": intent, "slots": slots, "source": "template"})
    return rows


def read_phrases(path=PHRASES):
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            row.setdefault("slots", {})
            rows.append(row)
    return rows


def write_jsonl(rows, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as out:
        for row in rows:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")


def split(rows, seed=SEED):
    """70/15/15 со стратификацией по источнику и намерению. Одинаковый текст не попадает в разные части."""
    groups, seen = defaultdict(list), set()
    for row in rows:
        key = nlu.clean(row["text"])
        if key in seen:
            continue
        seen.add(key)
        groups[row["source"], row["intent"]].append(row)
    parts = {"train": [], "val": [], "test": []}
    for key in sorted(groups):
        items = sorted(groups[key], key=lambda r: r["text"])
        random.Random(f"{seed}:{key}").shuffle(items)
        size = max(1, round(len(items) * 0.15)) if len(items) >= 4 else 0
        parts["test"] += items[:size]
        parts["val"] += items[size:2 * size]
        parts["train"] += items[2 * size:]
    return parts


def fit_rows(rows, C=10.0):
    """Реплики людей весят больше шаблонов: шаблонов на порядок больше, а главная цель — живой язык."""
    prepared = [nlu.analyze(r["text"]).prepared for r in rows]
    weights = [6.0 if r["source"] in HUMAN_SOURCES else 1.0 for r in rows]
    return nlu.fit(prepared, [r["intent"] for r in rows], weights, C=C)


def _pairs(slots):
    out = set()
    for key, value in slots.items():
        if isinstance(value, (list, tuple)):
            out |= {(key, str(v)) for v in value}
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            out.add((key, str(round(float(value)))))
        else:
            out.add((key, str(value)))
    return out


def evaluate(rows, model):
    """macro-F1 намерений и micro-F1 пар (слот, значение) всей цепочки: модель, правила, отбор слотов по намерению."""
    from sklearn.metrics import f1_score
    gold, pred, tp, fp, fn, missed = [], [], 0, 0, 0, 0
    by_slot = defaultdict(lambda: [0, 0, 0])
    errors = []
    for row in rows:
        result = nlu.parse(row["text"], model=model)
        gold.append(row["intent"])
        pred.append(result.intent)
        missed += result.intent == "unknown" or (result.intent == "refine" and not result.slots and not result.drop)
        want, got = _pairs(row["slots"]), _pairs(result.slots)
        tp += len(want & got)
        fp += len(got - want)
        fn += len(want - got)
        for name, value in want & got:
            by_slot[name][0] += 1
        for name, value in got - want:
            by_slot[name][1] += 1
        for name, value in want - got:
            by_slot[name][2] += 1
        if row["intent"] != result.intent or want != got:
            errors.append({"text": row["text"], "gold": row["intent"], "pred": result.intent, "missed": sorted(want - got), "extra": sorted(got - want)})
    labels = sorted(set(gold))
    per_intent = f1_score(gold, pred, labels=labels, average=None, zero_division=0)
    f1 = lambda a, b, c: 2 * a / (2 * a + b + c) if a else 0.0
    return {"n": len(rows), "macro_f1": float(per_intent.mean()) if labels else None, "slots_f1": f1(tp, fp, fn),
            "accuracy": sum(a == b for a, b in zip(gold, pred)) / len(gold) if gold else None,
            "not_understood_share": 100 * missed / len(gold) if gold else None,
            "by_intent": {k: float(v) for k, v in zip(labels, per_intent)},
            "by_slot": {k: f1(*v) for k, v in sorted(by_slot.items())}}, errors
