"""Разбор реплики чата: нормализация, числа, слоты и намерение. Только локальные модели: pymorphy3, rapidfuzz, scikit-learn."""
import logging
import re
from functools import lru_cache
from types import SimpleNamespace

from django.db.utils import OperationalError, ProgrammingError
from rapidfuzz import fuzz, process

from realty import normalize

log = logging.getLogger(__name__)

INTENTS = ["search", "refine", "district_price", "estimate", "forecast", "compare", "reaction", "greeting", "reset",
           "off_topic"]
CORE = {"deal", "price_max", "price_min", "currency", "rooms", "ptype", "district", "landmark", "floor_min", "floor_max",
        "not_first", "not_last", "condition", "material", "area_min", "area_max"}
# Какие слоты имеют смысл при каком намерении: «до 10 тысяч» в вопросе про машину не бюджет.
KEEP = {"search": CORE, "refine": CORE | {"any", "more", "confirm"},
        "district_price": {"deal", "rooms", "ptype", "district"},
        "estimate": {"price", "currency", "ordinal", "rooms", "ptype"},
        "forecast": {"deal", "district", "ptype", "horizon"},
        "compare": {"ordinal", "district", "ptype"},
        "reaction": {"reaction", "reason", "ordinal"}}
CONDITION_ORDER = ["euro", "good", "average", "pso", "unfinished"]
MATERIALS = ["brick", "panel", "monolith", "block", "other"]
AREA_MARGIN = 10  # «60 квадратов» в разговоре значит примерно 50–70


# --- морфология и опечатки

@lru_cache(maxsize=1)
def _morph():
    import pymorphy3
    return pymorphy3.MorphAnalyzer()


@lru_cache(maxsize=50_000)
def lemma(word):
    return _morph().parse(word)[0].normal_form


@lru_cache(maxsize=50_000)
def _known(word):
    return _morph().word_is_known(word)


VOCAB = set("""квартира квартиру квартиры квартире квартирка квартирку двушка двушку двушки трешка трешку трешки
однушка однушку однушки студия студию комната комнаты комнат комнатная комнатную однокомнатная однокомнатную
двухкомнатная двухкомнатную трехкомнатная трехкомнатную четырехкомнатная куплю купить покупка покупку покупаю снять
сниму снимаю аренда аренду аренды арендовать тысяч тысячи тысяча миллион миллиона долларов доллара бюджет этаж этаже
этажа первый первом последний последнем ремонт ремонтом евроремонт кирпич кирпичный кирпичном панель панельный монолит
монолитный метров квадратов площадь район районе центр центре нравится подходит дорого прогноз сравни сравнить цена
меньше больше дороже дешевле менее более месяце месяца месяцев четырехкомнатную пятикомнатная пятикомнатную первого последнего хорошо хороший нормальный первая вторая третья вторую третью
цены цену стоит сколько привет здравствуйте заново сброс начать хочу нужна нужен нужно подбери покажи""".split())
_TYPOS = {"ищю": "ищу", "хочю": "хочу", "щас": "сейчас", "тыщ": "тысяч", "тыщи": "тысячи", "скока": "сколько",
          "скоко": "сколько", "сколко": "сколько", "кв-ра": "квартира"}


@lru_cache(maxsize=50_000)
def _fix_word(word):
    if word in _TYPOS:
        return _TYPOS[word]
    if len(word) < 4 or word in VOCAB or not re.fullmatch(r"[а-я]+", word) or stem(word) in _place_tokens():
        return word
    if _known(word):  # словарь знает и опечатки вроде «арнда» и «центе» (цент), поэтому порог только выше
        if len(word) < 5:
            return word
        cutoff = 88
    else:
        cutoff = 80 if len(word) >= 6 else 75
    hit = process.extractOne(word, VOCAB, scorer=fuzz.ratio, score_cutoff=cutoff)
    return hit[0] if hit else word


# --- нормализация и числа

def clean(text):
    t = str(text or "").lower().replace("ё", "е").replace("²", "2")
    t = re.sub(r"(?<=\d)\s*(?:кв\.?\s*м\.?|м\.?\s*кв\.?)(?![а-я])", " м2", t)
    t = re.sub(r"(\d)[.,](\d{3})(?!\d)", r"\1\2", t)  # 100.000
    t = re.sub(r"(?<!\d)(\d{2,3}) (\d{3})(?!\d)", r"\1\2", t)  # 100 000
    t = re.sub(r"[^\w$+\-/.,]", " ", t).replace("_", " ")
    t = re.sub(r"(?<!\d)[.,]|[.,](?!\d)", " ", t)
    t = re.sub(r"(?<=[а-яa-z])-(?=[а-яa-z\d])", " ", t)  # кок-жар, юг-2
    t = re.sub(r"(?<=[а-я]{2})(?=\d)", " ", t)  # юг2, восток5
    t = re.sub(r"(\d)(?=долл|бакс|сом|тыс|млн|мил|этаж|метр|квадр|комн)", r"\1 ", t)
    return " ".join(t.split())


_WORDS = {"один": 1, "одна": 1, "одну": 1, "два": 2, "две": 2, "двух": 2, "три": 3, "трех": 3, "четыре": 4, "четырех": 4,
          "пять": 5, "пяти": 5, "шесть": 6, "шести": 6, "семь": 7, "семи": 7, "восемь": 8, "восьми": 8, "девять": 9,
          "девяти": 9, "десять": 10, "десяти": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14,
          "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19, "двадцать": 20,
          "двадцати": 20, "тридцать": 30, "тридцати": 30, "сорок": 40, "сорока": 40, "пятьдесят": 50, "пятидесяти": 50,
          "шестьдесят": 60, "шестидесяти": 60, "семьдесят": 70, "семидесяти": 70, "восемьдесят": 80, "восьмидесяти": 80,
          "девяносто": 90, "девяноста": 90, "сто": 100, "ста": 100, "двести": 200, "двухсот": 200, "триста": 300,
          "трехсот": 300, "четыреста": 400, "четырехсот": 400, "пятьсот": 500, "пятисот": 500, "шестьсот": 600,
          "шестисот": 600, "семьсот": 700, "семисот": 700, "восемьсот": 800, "восьмисот": 800, "девятьсот": 900,
          "девятисот": 900, "полтора": 1.5, "полторы": 1.5, "полутора": 1.5}


def _scale(token):
    if re.fullmatch(r"тысяч\w*|тыс|тыщ\w*|штук\w*|кусков|кусок", token):
        return 1000
    if re.fullmatch(r"миллион\w*|млн|лям\w*|лимон\w*", token):
        return 1_000_000
    return None


def numbers(t):
    """Числа словами и с множителем в обычные цифры: «сто двадцать тысяч», «полтора миллиона», «100к», «1,5 млн»."""
    t = re.sub(r"\bпол\s*(?:миллиона|лимона|ляма)\b", "500000", t)
    t = re.sub(r"\bпол\s*тысячи\b", "500", t)
    out, current = [], None
    for token in t.split():
        scale = _scale(token)
        if token in _WORDS:
            current = (current or 0) + _WORDS[token]
        elif re.fullmatch(r"\d+(?:[.,]\d+)?", token):
            if current is not None:
                out.append(_plain(current))
            current = float(token.replace(",", "."))
        elif scale and (current is not None or not token.startswith(("штук", "кус"))):
            out.append(_plain((current if current is not None else 1) * scale))
            current = None
        else:
            if current is not None:
                out.append(_plain(current))
                current = None
            out.append(token)
    if current is not None:
        out.append(_plain(current))

    def thousands(m):
        value = float(m[1].replace(",", "."))
        return _plain(value * 1000) if value >= 10 or value != int(value) else m[0]
    return re.sub(r"(?<![\d.])(\d+(?:[.,]\d+)?)\s*(?:к|k|т|тр)(?![\wа-я])", thousands, " ".join(out))


def _plain(value):
    return str(int(value)) if value == int(value) else str(value)


# --- районы и ориентиры

_END = re.compile(r"(?:ами|ями|ого|его|ому|ему|ыми|ими|ах|ях|ом|ем|ой|ей|ий|ый|ая|яя|ое|ее|ые|ие|ую|юю|ов|ев|а|е|и|й|о|у|ы|ю|я)$")


def stem(word):
    if word.isdigit():
        return word
    cut = _END.sub("", word)
    return cut if len(cut) >= 3 or word in ("юге", "юга", "югу") else word


_index_of = None
_index = None


def _places():
    """Алиасы районов и ориентиров по основам слов: так «на Джале» и «Асанбае» совпадают с алиасом без склонений."""
    global _index, _index_of
    tables = normalize._tables()
    if _index_of is not tables:
        exact = {}
        for alias, name in tables.alias.items():
            exact[" ".join(stem(w) for w in alias.split())] = ("district", name)
        for alias, name in tables.mark.items():  # ориентир важнее: «Дордой Плаза» не район Дордой
            exact[" ".join(stem(w) for w in alias.split())] = ("landmark", name)
        tokens = {w for key in exact for w in key.split() if not w.isdigit()}
        _index_of, _index = tables, SimpleNamespace(exact=exact, tokens=tokens, fuzzy=[k for k in exact if not re.search(r"\d", k) and len(k) >= 4])
    return _index


def _place_tokens():
    return _places().tokens


def _find_places(t):
    """Районы и ориентиры в тексте; найденное вырезается, чтобы цифры в «юг 2» и «10 мкр» не стали ценой."""
    districts, landmarks = [], []

    def micro(m):
        name = f"{m[1] or m[2]} мкр"
        if normalize.norm_text(name) in normalize._tables().alias:
            districts.append(normalize._tables().alias[normalize.norm_text(name)])
            return " дст "
        return m[0]
    t = re.sub(r"\b(\d{1,2})\s*(?:-?[а-я]{1,2}\s+)?(?:мкр\w*|микрорайон\w*)\b|\b(?:мкр\w*|микрорайон\w*)\s*(\d{1,2})\b", micro, t)
    tokens, places, i = t.split(), _places(), 0
    out = []
    while i < len(tokens):
        hit, size = None, 1
        for size in (3, 2, 1):  # сначала точные основы, иначе неточное окно из трёх слов съест предлог после района
            hit = places.exact.get(" ".join(stem(w) for w in tokens[i:i + size])) if i + size <= len(tokens) else None
            if hit:
                break
        if not hit:
            for size in (2, 1):
                window = tokens[i:i + size]
                key = " ".join(stem(w) for w in window)
                if len(window) == size and re.fullmatch(r"[а-я ]+", key) and "дст" not in window and (size > 1 or (len(key) >= 4 and not _known(window[0]))):
                    near = process.extractOne(key, places.fuzzy, scorer=fuzz.ratio, score_cutoff=90 if size > 1 else 80)
                    hit = places.exact[near[0]] if near else None
                if hit:
                    break
        if hit and hit[1] == "Центр" and i and tokens[i - 1].startswith("торгов"):
            hit = None  # торговый центр не район
        if hit:
            (districts if hit[0] == "district" else landmarks).append(hit[1])
            out.append("дст" if hit[0] == "district" else "лнд")
            i += size
        else:
            out.append(tokens[i])
            i += 1
    return " ".join(out), list(dict.fromkeys(districts)), list(dict.fromkeys(landmarks))


# --- слоты

_ROOM_WORDS = [(r"однуш\w*|однешк\w*|однокомн\w*", "1"), (r"двуш\w*|двух[аиу]\b|двухкомн\w*", "2"),
               (r"треш\w*|трех[аиу]\b|трехкомн\w*", "3"), (r"четверк\w*|четырешк\w*|четырехкомн\w*", "4"),
               (r"пятикомн\w*|пятерк\w*", "5"), (r"шестикомн\w*", "6"), (r"студи\w*", "1")]
_ROOM_UNIT = r"(?:-?\s*х\s+)?(?:к\b|ком\b|комн\w*)"


def _rooms(t, slots):
    found = []

    def word(m, value):
        found.append(value)
        slots["ptype"] = "apartment"
        return " "
    for pattern, value in _ROOM_WORDS:
        t = re.sub(rf"\b(?:{pattern})", lambda m, v=value: word(m, v), t)
    if re.search(r"\d\s*(?:-?\s*х\s+)?комнатн(?:ая|ую|ой|ые|ых)", t):
        slots["ptype"] = "apartment"

    def at_least(m):
        found.append(f"{m[1]}+")
        return " "

    def both(m):
        found.extend([m[1], m[2]])
        return " "

    def single(m):
        found.append(m[1])
        return " "
    t = re.sub(rf"\b(?:от|не меньше|минимум)\s+(\d)\s*{_ROOM_UNIT}", at_least, t)
    t = re.sub(rf"(?<![\d.])(\d)\s*(?:-|или|и|,)\s*(\d)\s*{_ROOM_UNIT}", both, t)
    t = re.sub(rf"(?<![\d.])(\d)\s*-?\s*{_ROOM_UNIT}", single, t)
    t = re.sub(r"(?<![\d.])(\d)\s*-?\s*х\b(?=\s*(?:кв|комн))", single, t)
    if found:
        slots["rooms"] = sorted(set(found))
    return t


_N = r"(\d{1,2}(?!\d)(?:-?[а-я]{1,2}\b)?|перв\w+|втор\w+|трет\w+|четверт\w+|пят\w+|шест\w+|седьм\w+|восьм\w+|девят\w+|десят\w+)"
_ORDINALS = [("перв", 1), ("втор", 2), ("трет", 3), ("четверт", 4), ("пят", 5), ("шест", 6), ("седьм", 7), ("восьм", 8),
             ("девят", 9), ("десят", 10)]
_NOT_MONEY = r"(?!\s*(?:метр|м2|кв\b|квадр|\$|долл|сом|бакс|тыс))"


def _order(word):
    digits = re.match(r"\d+", word)
    if digits:
        return int(digits[0])
    return next((n for prefix, n in _ORDINALS if word.startswith(prefix)), None)


def _floors(t, slots):
    def setter(low=None, high=None):
        def apply(m):
            if low is not None:
                slots["floor_min"] = _order(m[1]) + low
            if high is not None:
                slots["floor_max"] = _order(m[1]) + high
            return " "
        return apply

    def between(m):
        slots["floor_min"], slots["floor_max"] = _order(m[1]), _order(m[2])
        return " "

    def flag(name):
        def apply(m):
            slots[name] = True
            return " "
        return apply
    t = re.sub(rf"\b(?:с|от)\s+{_N}\s+(?:по|до)\s+{_N}\s+этаж\w*", between, t)
    t = re.sub(r"\b(\d{1,2})\s*-\s*(\d{1,2})\s*этаж\w*", between, t)
    t = re.sub(r"\b(?:не\s+(?:на\s+)?|кроме\s+|без\s+)(?:1(?:-?[а-я]{1,2})?|перв\w+)(?!\s+взнос)(?:\s+этаж\w*)?", flag("not_first"), t)
    t = re.sub(r"\b(?:и\s+)?(?:не\s+(?:на\s+)?|кроме\s+|без\s+)послед\w+(?:\s+этаж\w*)?", flag("not_last"), t)
    t = re.sub(rf"(?:\bэтаж\w*\s+)?\bне\s+выше\s+{_N}{_NOT_MONEY}(?:\s+этаж\w*)?", setter(high=0), t)
    t = re.sub(rf"(?:\bэтаж\w*\s+)?\bне\s+ниже\s+{_N}{_NOT_MONEY}(?:\s+этаж\w*)?", setter(low=0), t)
    t = re.sub(rf"(?:\bэтаж\w*\s+)?\bниже\s+{_N}{_NOT_MONEY}(?:\s+этаж\w*)?", setter(high=-1), t)
    t = re.sub(rf"(?:\bэтаж\w*\s+)?\bвыше\s+{_N}{_NOT_MONEY}(?:\s+этаж\w*)?", setter(low=1), t)
    t = re.sub(rf"\bдо\s+{_N}\s+этаж\w*", setter(high=0), t)
    t = re.sub(rf"\b(?:от|с)\s+{_N}\s+этаж\w*", setter(low=0), t)
    t = re.sub(rf"(?:\bна\s+)?\b{_N}\s+этаж(?![нк])\w*", setter(low=0, high=0), t)
    return t


_AREA_UNIT = r"(?:м2|м\b|метр\w*|квадрат\w*|квадр\w*|кв\b)"


def _area(t, slots):
    def put(low=None, high=None):
        def apply(m):
            if low:
                slots["area_min"] = int(m[low])
            if high:
                slots["area_max"] = int(m[high])
            return " "
        return apply

    def near(m):
        slots["area_min"], slots["area_max"] = int(m[1]) - AREA_MARGIN, int(m[1]) + AREA_MARGIN
        return " "
    t = re.sub(rf"(?:\bот\s+)?\b(\d{{2,3}})\s*(?:-|до)\s*(\d{{2,3}})\s*{_AREA_UNIT}", put(1, 2), t)
    t = re.sub(rf"\b(?:от|не меньше|не менее|минимум|больше|более)\s+(\d{{2,3}})\s*{_AREA_UNIT}", put(1), t)
    t = re.sub(rf"\b(?:до|не больше|не более|максимум|меньше|менее)\s+(\d{{2,3}})\s*{_AREA_UNIT}", put(None, 1), t)
    t = re.sub(r"\bплощад\w*\s+(?:от|не меньше|не менее|минимум)\s+(\d{2,3})", put(1), t)
    t = re.sub(r"\bплощад\w*\s+(?:до|не больше|не более)\s+(\d{2,3})", put(None, 1), t)
    t = re.sub(r"\bплощад\w*\s+(\d{2,3})", near, t)
    t = re.sub(rf"(?:\b(?:около|примерно)\s+)?\b(\d{{2,3}})\s*{_AREA_UNIT}", near, t)
    return t


_CUR = r"(\$|долл\w*|дол\b|бакс\w*|usd|сом\w*|kgs)"
_NUM = r"(\d+(?:\.\d+)?)"
_MAX_WORDS = (r"до|не дороже|не больше|не более|максимум|макс|дешевле|меньше|в пределах|бюджет\w*(?:\s+до)?|потолок|за|"
              r"цена|ценой|около|примерно|где то|есть|хватит")


def _currency(value):
    if not value:
        return None
    return "kgs" if value.startswith(("сом", "kgs")) else "usd"


def _money(t, slots, expect=None):
    t = re.sub(r"\$\s*(\d)", r"\1 $ ", t) if re.search(r"\$\s*\d", t) else t

    def note(cur):
        if _currency(cur):
            slots["currency"] = _currency(cur)

    def between(m):
        low, high = float(m[1]), float(m[3])
        if low < 1000 <= high:  # «от 50 до 80 тысяч»: множитель сказан один раз, в конце
            low *= 1_000_000 if high >= 1_000_000 and low < 100 else 1000
        if high >= 10 and low <= high:
            slots["price_min"], slots["price_max"] = low, high
            note(m[2] or m[4])
            return " "
        return m[0]

    def lower(m):
        slots["price_min"] = float(m[1])
        note(m[2])
        return " "

    def upper(m):
        if float(m[1]) < 10 and not m[2]:
            return m[0]
        slots["price_max"] = float(m[1])
        note(m[2])
        return " "
    t = re.sub(rf"(?:\bот\s+)?(?<![\w.]){_NUM}\s*{_CUR}?\s*(?:-|–|\bдо\b|\bпо\b)\s*{_NUM}\s*{_CUR}?(?!\w)", between, t)
    t = re.sub(rf"\b(?:от|(?<!не )дороже|не меньше|не дешевле|минимум)\s+(?:чем\s+)?{_NUM}\s*{_CUR}?(?!\w)", lower, t)
    t = re.sub(rf"\b(?:{_MAX_WORDS})\s+(?:чем\s+)?{_NUM}\s*{_CUR}?(?!\w)", upper, t)
    t = re.sub(rf"(?<![\w.]){_NUM}\s*{_CUR}(?!\w)", upper, t)
    if "price_max" not in slots:
        t = re.sub(r"(?<![\w.])(\d{3,})(?![\w.])", lambda m: _bare(m, slots), t)
    if expect == "budget" and "price_max" not in slots:
        t = re.sub(r"(?<![\w.])(\d+)(?![\w.])", lambda m: _bare(m, slots), t)
    return t


def _bare(m, slots):
    if "price_max" in slots:
        return m[0]
    slots["price_max"] = float(m[1])
    return " "


_CONDITIONS = [(r"\bевро\w*|дизайнерск\w*", ["euro"]),
               (r"\b(?:хорош|нормальн|свеж|отличн|приличн)\w*\s+ремонт\w*|\bс\s+ремонтом\b|\bремонт\w*\s+(?:\w+\s+){0,3}(?:хорош|нормальн|свеж|отличн)\w*", ["euro", "good"]),
               (r"\bсредн\w*\s+ремонт\w*|косметическ\w*|косметик\w*", ["average"]),
               (r"\bпсо\b|самоотделк\w*|чернов\w*|без\s+ремонт\w*|без\s+отделк\w*|под\s+отделку|коробк\w*", ["pso"]),
               (r"недостро\w*|строящ\w*", ["unfinished"])]
_MATERIALS = {"brick": r"кирпич\w*", "panel": r"панел\w*", "monolith": r"монолит\w*", "block": r"блочн\w*|блок\w*"}
_DEAL_SALE = r"\b(?:куп(?:лю|ить|им|ит|ил|ила|или|ка|ке|ку|ки)|покуп\w*|приобр\w*|продаж\w*|прода[ею]т\w*)\b"
_DEAL_RENT = r"\b(?:сня\w*|сниму|снимем|снимаю|снимать|снимет|аренд\w*|съем\w*|на месяц|в месяц|на долгий срок|длительн\w+ срок)\b"
_APARTMENT = r"\b(?:квартир\w*|кв\b|хат\w*)"
_HOUSE = r"(?<!кирпичный )(?<!панельный )(?<!монолитный )\b(?:дом|дома|домик\w*|коттедж\w*|особняк\w*)\b"
_COMMERCIAL = r"\b(?:офис\w*|магазин\w*|помещени\w*|коммерч\w*|склад\w*)"
_REASONS = [("floor_low", r"\bэтаж\w*\s+(?:\w+\s+)?низк\w*|\bнизк\w*\s+этаж\w*|\bнизко\b"),
            ("floor_high", r"\bэтаж\w*\s+(?:\w+\s+)?высок\w*|\bвысок\w*\s+этаж\w*|\bвысоко\b"),
            ("price_high", r"\bдорог\w*|\bдороговат\w*|цена\s+(?:кусается|высок\w*)|завышен\w*"),
            ("area_small", r"\bмаленьк\w*|\bтесн\w*|\bмала\b|\bмаловат\w*"),
            ("area_big", r"\bслишком\s+больш\w*|\bогромн\w*|\bвелика\b"),
            ("condition_bad", r"\bремонт\w*\s+(?:\w+\s+)?(?:плох\w*|себе|ужасн\w*|стар\w*)|\bплох\w*\s+ремонт\w*|\bбез\s+ремонт\w*"),
            ("location_bad", r"\bрайон\w*\s+(?:\w+\s+)?(?:нрав\w*|плох\w*|подход\w*)|\bдалеко\b|\bплох\w*\s+район\w*|\bне\s+тот\s+район"),
            ("material_bad", r"\bматериал\w*\s+(?:\w+\s+)?(?:подход\w*|нрав\w*|плох\w*)|\b(?:панел|кирпич|монолит)\w*\s+не\s+хочу|\bне\s+хочу\s+(?:панел|кирпич|монолит)\w*")]
_LIKE = r"\bнрав\w*|\bпонрав\w*|\bподход\w*|\bбер\w*|\bотличн\w*|\bхорош\w*|\bсупер\b|\bкласс\w*|то что надо|\bинтересн\w*"
_DISLIKE = r"\bне\s+(?:\w+\s+)?(?:нрав\w*|подход\w*|то\b|интересн\w*|хочу)|\bотстой\w*|\bмимо\b|\bубери\w*|\bплох\w*"
_ANY = r"^(?:любой|любая|любое|любые|не важно|неважно|без разницы|все равно|как угодно|не принципиально|пофиг|не знаю|пока не знаю|пропустить)$"
_ANY_FOR = {"district": "район\\w*", "budget": "бюджет\\w*|цен\\w*", "floor": "этаж\\w*", "condition": "ремонт\\w*",
            "material": "материал\\w*", "rooms": "комнат\\w*", "area": "площад\\w*"}
_ANY_TAIL = r"(?:не\s+важ\w*|неважно|любой|любая|любые|без разницы|не принципиально)"
_MORE = r"^(?:(?:покажи|показать|дай|давай|а|есть)\s+)?(?:еще|следующ\w+|дальше|другие)(?:\s+вариант\w*)?(?:\s+есть)?$"
_YES = r"^(?:да|ага|угу|давай|ок|окей|хорошо|конечно|согласен|согласна|можно|подними\w*|ок подними\w*)(?:\s+\w+)?$"
_NO = r"^(?:нет|неа|не надо|не нужно|не хочу|не стоит)$"


def analyze(text, expect=None):
    """Все возможные слоты реплики и текст для классификатора. Слоты ещё не отфильтрованы по намерению."""
    base = " ".join(_fix_word(w) for w in clean(text).split())
    slots, drop = {}, []
    t, districts, landmarks = _find_places(numbers(base))
    original = t
    if districts:
        slots["district"] = sorted(districts)
    if landmarks:
        slots["landmark"] = landmarks[0]
    if re.search(_DEAL_RENT, t):
        slots["deal"] = "rent"
    elif re.search(_DEAL_SALE, t):
        slots["deal"] = "sale"
    t = _rooms(t, slots)
    t = _floors(t, slots)
    t = _area(t, slots)

    horizon = re.search(r"\b(?:через|на|за|в)\s+(?:(\d{1,2})\s*мес\w*|(полгода)|(следующ\w+\s+)?(месяц\w*)|(квартал))\b", t)
    if horizon:
        slots["horizon"] = int(horizon[1]) if horizon[1] else 6 if horizon[2] else 1 if horizon[4] else 3
        t = t.replace(horizon[0], " ")
    t = re.sub(r"\b\d{1,2}\s*(?:лет|года?|минут\w*|час\w*|км)\b", " ", t)

    for pattern, value in _CONDITIONS:
        if re.search(pattern, t):
            slots["condition"] = value
            break
    negative = re.findall(r"\b(?:не|кроме|без)\s+(кирпич\w*|панел\w*|монолит\w*|блочн\w*)", t)
    materials = [code for code, pattern in _MATERIALS.items() if re.search(rf"\b(?:{pattern})", t)]
    if negative:
        slots["material"] = [m for m in MATERIALS if not any(re.fullmatch(_MATERIALS.get(m, "-"), n) for n in negative)]
    elif materials:
        slots["material"] = materials

    if re.search(_APARTMENT, t):
        slots["ptype"] = "apartment"
    elif re.search(_COMMERCIAL, t):
        slots["ptype"] = "commercial"
    elif re.search(_HOUSE, t):
        slots["ptype"] = "house"

    for name, pattern in _ANY_FOR.items():
        if re.search(rf"\b(?:{pattern})\s+{_ANY_TAIL}", t):
            drop.append(name)
    if drop or re.fullmatch(_ANY, base):
        slots["any"] = True

    ordinal = [_order(w) for w in re.findall(r"\b(перв\w+|втор\w+|трет\w+|четверт\w+|пят\w+)\b", t) if not w.startswith("пятниц")]
    ordinal += [int(x) for x in re.findall(r"\bвариант\w*\s*(\d)\b|\b(?<!\d)(\d)\s*вариант", t) for x in x if x]
    digits = [int(x) for x in re.findall(r"(?<![\d.])([1-9])(?![\d.])", t)]
    if ordinal:
        slots["ordinal"] = list(dict.fromkeys(ordinal))

    if expect == "rooms" and "rooms" not in slots and digits:
        slots["rooms"] = [str(digits[0])]
    elif expect == "area" and "area_min" not in slots:
        t = re.sub(r"(?<![\d.])(\d{2,3})(?![\d.])", lambda m: (slots.__setitem__("area_min", int(m[1])), " ")[1], t, count=1)
    t = _money(t, slots, expect)

    if re.fullmatch(_MORE, base):
        slots["more"] = True
    if not any(k in slots for k in CORE) and "any" not in slots and "more" not in slots:
        if re.fullmatch(_YES, base):
            slots["confirm"] = "yes"
        elif re.fullmatch(_NO, base):
            slots["confirm"] = "no"

    reason = next((code for code, pattern in _REASONS if re.search(pattern, base)), None)
    if reason:
        slots["reason"] = reason
    if reason or re.search(_DISLIKE, base):
        slots["reaction"] = "dislike"
    elif re.search(_LIKE, base):
        slots["reaction"] = "like"

    return SimpleNamespace(slots=slots, drop=drop, digits=digits, base=base, prepared=_prepared(original, slots),
                           add=bool(re.search(r"\b(?:добавь|также|тоже|еще|или)\b", base)))


def _prepared(text, slots):
    """Текст для классификатора: леммы, значения заменены метками, чтобы модель не заучивала конкретные районы и суммы."""
    words = []
    for token in text.split():
        if re.fullmatch(r"\d+(?:\.\d+)?", token):
            words.append("чсл")
        else:
            words.append(lemma(token) if re.fullmatch(r"[а-я]+", token) else token)
    marks = [f"мрк{k}" for k in ("deal", "rooms", "price_max", "condition", "material", "floor_min", "not_first") if k in slots]
    return " ".join(words + marks)


# --- намерение

_RULES = [
    ("reset", r"^(?:сброс\w*|заново|обнули\w*)$|\bначн\w+\s+(?:сначала|заново)|\bначать\s+(?:заново|сначала)|\bзабудь\b|\bпо\s+новой\b|\bсбрось\b|\bочисти\b|\bнов\w+\s+(?:поиск|подбор)\b|\bдругой\s+поиск\b|\bвсе\s+отменить\b|\bудали\s+все\b|чистого\s+листа|\bстоп\b"),
    ("greeting", r"^(?:привет\w*|здравств\w*|здрасте|добр\w+\s+(?:день|утро|вечер)|доброго\s+\w+|салам\w*|хай|спасибо\w*|пока|до свидания|помощь)\b|\bкто\s+ты\b|\bчто\s+ты\s+умеешь\b|\bкак\s+тобой\b"),
    ("forecast", r"\bпрогноз\w*|\bвырастут\b|\bподорожа\w*|\bподешеве\w*|\bупадут\b|\bпадать\b|\bпадени\w*|\bснижени\w+\s+цен|\bбудет\s+(?:стоить|дороже|дешевле)|\bрост\s+цен|\bкуда\s+пойдут|\bподождать\b|\bизменятся\b|что\s+будет\s+с\s+цен"),
    ("compare", r"\bсравн\w+|\bразниц\w+|\bкакой\s+из\b|\bкакая\s+из\b|\bчто\s+лучше\b|\bчто\s+выгоднее\b|\bрядом\s*$|\bчто\s+посоветуешь\b|\bгде\s+дешевле\b"),
    ("estimate", r"\bвыгодн\w*|\bпереплат\w*|\bпереплачу\b|\bоцен\w+|\bсправедлив\w+\s+цен|\bадекватн\w*|\bнормальн\w+\s+цен|\bзавышен\w*|\bсвоих\s+денег|\bреальн\w+\s+цен|\bсторговать\b|\bдешевле\s+рынка"),
    ("district_price", r"\bсколько\s+(?:\w+\s+)?(?:стоит|стоят|просят|нужно\s+денег)|\bпочем\b|\bпо\s+чем\b|\bцена\s+(?:за|квадрат)|\bцены?\b|\bсредн\w+\s+(?:цен|стоимост|ценник)|\bстоимост\w*|\bмедиан\w*|\bценник\w*|\bрасценк\w*|\bсамый\s+дешев"),
]


def rule_intent(text, slots):
    """Намерение по словам: запасной путь, пока модели нет, и подсказка для неуверенной модели."""
    base = " ".join(_fix_word(w) for w in clean(text).split())
    for intent, pattern in _RULES[:2]:
        if re.search(pattern, base):
            return intent
    if "reaction" in slots and (len(base.split()) <= 7) and not any(re.search(p, base) for i, p in _RULES[2:] if i != "district_price"):
        return "reaction"
    for intent, pattern in _RULES[2:]:
        if re.search(pattern, base):
            return intent
    if any(k in slots for k in ("any", "more", "confirm")):
        return "refine"
    if any(k in slots for k in CORE):
        searching = re.search(r"\b(?:ищу|ищем|куплю|сниму|снимем|хочу|нужн\w+|подбер\w+|покаж\w+|найд\w+|арендую|покупаю|планирую|интересует|есть)\b", base)
        return "search" if searching or len(slots) >= 3 else "refine"
    if re.search(r"\b(?:ищу|ищем|жиль\w*|квартир\w*)\b", base):
        return "search"
    return None


_model_cache = (None, None)
_mode_note = ""


def load_model():
    """Активная версия из реестра. Нет таблицы, строки или файла: работаем на правилах и пишем об этом в журнал один раз."""
    global _model_cache, _mode_note
    from pricing.registry import active, load_artifact
    try:
        row = active("chat")
    except (OperationalError, ProgrammingError):
        row = None
    if row is None:
        note = "модели разбора нет: работают правила; обучить можно командой train_chat"
        if _mode_note != note:
            log.warning(note)
        _mode_note, _model_cache = note, (None, None)
        return None
    if _model_cache[0] != row.version:
        artifact = load_artifact(row)
        if artifact is None:
            note = f"файл модели {row.artifact or row.version} не найден: работают правила; обучить можно командой train_chat"
            if _mode_note != note:
                log.warning(note)
            _mode_note, _model_cache = note, (None, None)
            return None
        _model_cache, _mode_note = (row.version, artifact), ""
    return _model_cache[1]


def mode():
    """Чем сейчас разбираются реплики: версия модели или правила; для отчёта chat_eval."""
    load_model()
    return _model_cache[0] or _mode_note


def fit(prepared, labels, weights=None, C=10.0):
    """TF-IDF по словам и символьным n-граммам плюс логистическая регрессия."""
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import FeatureUnion, Pipeline
    model = Pipeline([
        ("features", FeatureUnion([
            ("words", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, token_pattern=r"(?u)\b\w+\b")),
            ("chars", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), sublinear_tf=True, min_df=2))])),
        ("clf", LogisticRegression(C=C, max_iter=3000, class_weight="balanced"))])
    model.fit(prepared, labels, clf__sample_weight=weights)
    return model


def decide(model, seen, slots, text):
    """Итоговое намерение: уверенная модель, иначе правило, иначе наличие условий; если ничего нет, «не понял»."""
    rule = rule_intent(text, slots)
    if model is None:
        return rule or "unknown", 1.0 if rule else 0.0
    probs = model.predict_proba([seen])[0]
    best = probs.argmax()
    intent, p = model.classes_[best], float(probs[best])
    if p >= 0.5:
        return intent, p
    if rule:
        return rule, p
    if any(k in slots for k in CORE):
        return "refine", p
    return (intent, p) if p >= 0.3 else ("unknown", p)


def parse(text, expect=None, model=...):
    """Главная функция: намерение, отфильтрованные слоты и служебные признаки реплики."""
    seen = analyze(text, expect)
    use = load_model() if model is ... else model
    intent, confidence = decide(use, seen.prepared, seen.slots, text)
    if expect and intent in ("search", "off_topic", "unknown") and (seen.slots.keys() & (CORE | {"any", "confirm"})):
        intent = "refine"  # короткий ответ на заданный вопрос
    slots = {k: v for k, v in seen.slots.items() if k in KEEP.get(intent, ())}
    if intent == "estimate" and "price_max" in seen.slots:
        slots["price"] = seen.slots["price_max"]
    if intent == "compare" and len(seen.digits) >= 2:
        slots["ordinal"] = list(dict.fromkeys(seen.digits))
    return SimpleNamespace(intent=intent, confidence=confidence, slots=slots, drop=seen.drop, add=seen.add)

