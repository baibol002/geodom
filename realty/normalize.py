"""Справочники проекта и разбор текста объявлений: районы, ориентиры, улицы, адреса, числа, ремонт, материал."""
import re
from functools import lru_cache
from types import SimpleNamespace

from django.db.utils import OperationalError, ProgrammingError
from rapidfuzz import fuzz, process

from .models import District, Landmark

# Центры приблизительные, с точностью до квартала и грубее. Они нужны для демо-данных и подсказок,
# а координатами объявления не становятся никогда (раздел 8 ТЗ).
DISTRICTS = {
    "Центр": {"lat": 42.876, "lng": 74.604, "aliases": ["центр", "центр города", "center", "centre"]},
    "Золотой квадрат": {"lat": 42.870, "lng": 74.603, "aliases": ["золотой квадрат", "zolotoy kvadrat"]},
    "Джал": {"lat": 42.843, "lng": 74.572, "aliases": [
        "джал", "джаль", "жал", "jal", "dzhal", "djal", "нижний джал", "верхний джал", "средний джал",
        "джал 15", "джал 23", "джал 29", "джал 30", "джал артис", "джал арча"]},
    "Асанбай": {"lat": 42.820, "lng": 74.615, "aliases": ["асанбай", "asanbay", "asanbai"]},
    "Восток-5": {"lat": 42.844, "lng": 74.638, "aliases": ["восток 5", "восток5", "восток", "vostok 5", "vostok5"]},
    "Юг-2": {"lat": 42.845, "lng": 74.610, "aliases": ["юг 2", "юг2", "юг", "yug 2", "yug2"]},
    "Аламедин-1": {"lat": 42.880, "lng": 74.648, "aliases": ["аламедин 1", "аламедин1", "аламедин", "alamedin"]},
    "Тунгуч": {"lat": 42.857, "lng": 74.672, "aliases": ["тунгуч", "tunguch"]},
    "Ак-Орго": {"lat": 42.905, "lng": 74.530, "aliases": ["ак орго", "акорго", "ак-орго", "ak orgo"]},
    "Кок-Жар": {"lat": 42.828, "lng": 74.580, "aliases": ["кок жар", "кокжар", "kok zhar", "kok jar"]},
    "Арча-Бешик": {"lat": 42.890, "lng": 74.635, "aliases": ["арча бешик", "арчабешик", "archa beshik"]},
    "Рабочий городок": {"lat": 42.858, "lng": 74.577, "aliases": ["рабочий городок", "рабгородок"]},
    "Токольдош": {"lat": 42.860, "lng": 74.588, "aliases": ["токольдош", "токолдош", "tokoldosh"]},
    "Дордой": {"lat": 42.918, "lng": 74.618, "aliases": ["дордой", "dordoi", "dordoy"]},
    "Кызыл-Аскер": {"lat": 42.866, "lng": 74.662, "aliases": ["кызыл аскер", "кызыласкер", "kyzyl asker"]},
    "Пишпек": {"lat": 42.895, "lng": 74.625, "aliases": ["пишпек", "pishpek"]},
    "Учкун": {"lat": 42.890, "lng": 74.620, "aliases": ["учкун", "uchkun"]},
    "Кара-Жыгач": {"lat": 42.910, "lng": 74.560, "aliases": ["кара жыгач", "карашыгач", "kara zhygach"]},
    "Южная Магистраль": {"lat": 42.827, "lng": 74.600, "aliases": ["южная магистраль", "южка"]},
    "Молодая Гвардия": {"lat": 42.874, "lng": 74.584, "aliases": ["молодая гвардия", "мол гвардия"]},
    "5 мкр": {"lat": 42.844, "lng": 74.605, "aliases": ["5 мкр", "мкр 5", "5 микрорайон"]},
    "6 мкр": {"lat": 42.840, "lng": 74.610, "aliases": ["6 мкр", "мкр 6", "6 микрорайон"]},
    "7 мкр": {"lat": 42.839, "lng": 74.619, "aliases": ["7 мкр", "мкр 7", "7 микрорайон"]},
    "8 мкр": {"lat": 42.832, "lng": 74.611, "aliases": ["8 мкр", "мкр 8", "8 микрорайон"]},
    "9 мкр": {"lat": 42.829, "lng": 74.618, "aliases": ["9 мкр", "мкр 9", "9 микрорайон"]},
    "10 мкр": {"lat": 42.819, "lng": 74.616, "aliases": ["10 мкр", "мкр 10", "10 микрорайон"]},
    "11 мкр": {"lat": 42.826, "lng": 74.626, "aliases": ["11 мкр", "мкр 11", "11 микрорайон"]},
    "12 мкр": {"lat": 42.822, "lng": 74.630, "aliases": ["12 мкр", "мкр 12", "12 микрорайон"]},
}

# Ориентиры помогают разобрать адрес и подсказать район, но сами адресом не считаются.
# Координаты приблизительные и не проверены (verified=False); где места не знаем, их нет.
LANDMARKS = {
    "Площадь Ала-Тоо": {"lat": 42.8766, "lng": 74.6038, "verified": True, "district": "Центр",
                        "aliases": ["площадь ала тоо", "ала тоо площадь"]},
    "Вефа": {"lat": 42.853, "lng": 74.615, "district": "Юг-2", "aliases": ["вефа", "вефы", "вефой", "вефе", "vefa"]},
    "Азия Молл": {"lat": 42.855, "lng": 74.586, "aliases": ["азия молл", "азиямолл", "азия молла", "asia mall"]},
    "Дворец спорта": {"lat": 42.872, "lng": 74.612, "district": "Центр",
                      "aliases": ["дворец спорта", "дворца спорта", "дворцом спорта"]},
    "Ошский рынок": {"lat": 42.875, "lng": 74.572,
                     "aliases": ["ошский рынок", "ошского рынка", "ошском рынке", "ош базар"]},
    "Орто-Сайский рынок": {"lat": 42.827, "lng": 74.617, "aliases": ["орто сайский рынок", "орто сай рынок"]},
    "Аламединский рынок": {"district": "Аламедин-1", "aliases": ["аламединский рынок", "аламединского рынка"]},
    "Чекиш-Ата рынок": {"aliases": ["чекиш ата", "чекишата"]},
    "Старый толчок": {"lat": 42.904, "lng": 74.598, "aliases": ["старый толчок", "старого толчка"]},
    "Дордой Плаза": {"lat": 42.876, "lng": 74.620, "aliases": ["дордой плаза", "дордой плазы", "dordoi plaza"]},
    "Бишкек Парк": {"lat": 42.875, "lng": 74.590, "aliases": ["бишкек парк", "bishkek park"]},
    "ЦУМ": {"lat": 42.877, "lng": 74.614, "district": "Центр", "aliases": ["цум"]},
    "ГУМ": {"lat": 42.876, "lng": 74.606, "district": "Центр", "aliases": ["гум"]},
    "Филармония": {"lat": 42.876, "lng": 74.590, "aliases": ["филармония", "филармонии"]},
    "Политех": {"lat": 42.844, "lng": 74.586, "aliases": ["политех", "политеха", "кгту"]},
    "Южные ворота": {"aliases": ["южные ворота", "южных ворот"]},
    "Технопарк": {"lat": 42.873, "lng": 74.619, "district": "Центр", "aliases": ["технопарк", "технопарка"]},
    "ТРЦ Ала-Арча": {"aliases": ["ала арча трц", "трц ала арча"]},
    "ТРЦ Таш-Рабат": {"aliases": ["таш рабат"]},
    "ТРЦ I-Mall": {"lat": 42.886, "lng": 74.633, "aliases": ["i mall", "imall", "ай молл"]},
    "ТЦ Весна": {"lat": 42.872, "lng": 74.577, "aliases": ["тц весна"]},
    "1000 мелочей": {"lat": 42.852, "lng": 74.614, "aliases": ["1000 мелочей", "тысяча мелочей"]},
    "Ак-Кеме": {"aliases": ["ак кеме"]},
}

# Настоящие улицы Бишкека. Ключ — каноническое название, значение — другие написания.
STREETS = {
    "Чуй": ["чуйский"], "Токтогула": ["токтогул"], "Московская": [], "Киевская": [], "Ахунбаева": ["ахунбаев"],
    "Юнусалиева": ["юнусалиев"], "Манаса": ["манас"], "Абдрахманова": ["абдрахманов"],
    "Айтматова": ["чынгыза айтматова", "ч айтматова"], "Горького": [], "Логвиненко": [], "Панфилова": [],
    "Боконбаева": ["жоомарта боконбаева"], "Фрунзе": [], "Жибек-Жолу": ["жибек жолу", "жибек жолу пр"],
    "Кулатова": [], "Токомбаева": ["алыкула токомбаева"], "Байтик Баатыра": ["байтик батыра"], "Суюмбаева": [],
    "Гагарина": [], "Ден Сяопина": ["дэн сяопина"], "Льва Толстого": ["л толстого", "толстого"], "Советская": [],
    "Медерова": [], "Тыналиева": [], "Куттубаева": [], "Шевченко": [], "Тыныстанова": [], "Орозбекова": [],
    "Исанова": [], "Турусбекова": [], "Раззакова": [], "Ибраимова": [], "Белинского": [], "Огонбаева": [],
    "Уметалиева": [], "Жукеева-Пудовкина": ["жукеева пудовкина"], "Щербакова": [], "Курманжан Датка": [],
    "Алматинская": ["алма атинская"], "7 Апреля": ["7 апреля"], "Матросова": [], "Репина": [], "Абая": [],
    "Минжилкиева": [], "Каралаева": [], "Токтоналиева": [], "Абдымомунова": [], "Сухэ-Батора": [], "Айни": [],
    "Сагымбая Манасчы": ["сагымбая"], "Скрябина": [], "Анкара": [], "Эркиндик": [], "Кольбаева": [],
    "Тоголок Молдо": ["тоголока молдо"], "Лермонтова": [], "Малдыбаева": [], "Мичурина": [], "Гоголя": [],
    "Молодая Гвардия": ["молодой гвардии"], "Южная Магистраль": [],
}
AMBIGUOUS_ALIASES = {"центр", "восток", "юг", "дордой", "пишпек"}  # обычные слова: только как поле целиком
FUZZY_DISTRICT_CUTOFF = 84  # «Джалл», «Асанбаи» находятся, «Вокзал», «Лондон», «Кант» нет
FUZZY_STREET_CUTOFF = 92


def norm_text(value):
    text = str(value or "").lower().replace("ё", "е")
    return re.sub(r"[\W_]+", " ", text).strip()


_MARKERS = re.compile(r"\b(?:район|р н|мкрн|мкр|микрорайон|м н|ж м|жм|жилмассив|рынок|базар|тц|трц)\b")


def _alternation(aliases):
    ordered = sorted(aliases, key=len, reverse=True)
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(a) for a in ordered) + r")(?!\w)") if ordered else None


def _db_rows(model, fields):
    try:
        return list(model.objects.values(*fields))
    except (OperationalError, ProgrammingError):
        return []


def _build_index():
    districts = {name: {"aliases": list(d["aliases"])} for name, d in DISTRICTS.items()}
    for row in _db_rows(District, ("name", "aliases")):
        districts.setdefault(row["name"], {"aliases": []})["aliases"] += row["aliases"] or []
    landmarks = {name: dict(d, aliases=list(d["aliases"])) for name, d in LANDMARKS.items()}
    for row in _db_rows(Landmark, ("name", "aliases", "lat", "lng")):
        known = landmarks.setdefault(row["name"], {"aliases": []})
        known["aliases"] += row["aliases"] or []
        known.update({k: row[k] for k in ("lat", "lng") if row[k] is not None})

    alias = {}
    for name, d in districts.items():
        for a in d["aliases"] + [name]:
            if norm_text(a):
                alias[norm_text(a)] = name
    mark = {}
    for name, d in landmarks.items():
        for a in d["aliases"] + [name]:
            if norm_text(a):
                mark[norm_text(a)] = name
    return SimpleNamespace(
        alias=alias, safe=_alternation([a for a in alias if a not in AMBIGUOUS_ALIASES]),
        fuzzy=[a for a in alias if len(a) >= 3 and not a[0].isdigit()],
        landmarks=landmarks, mark=mark, mark_re=_alternation(list(mark)))


_index = None


def _tables():
    global _index
    if _index is None:
        _index = _build_index()
    return _index


def reload_dictionaries():
    """Перечитать таблицы: администратор мог добавить алиас в админке."""
    global _index
    _index = None
    _district.cache_clear()
    find_landmark.cache_clear()
    _area_name.cache_clear()


def load_dictionaries():
    """Загрузить справочники в District и Landmark. Повторный запуск не трогает правки администратора."""
    for name, d in DISTRICTS.items():
        row, created = District.objects.get_or_create(
            name=name, defaults={"aliases": d["aliases"], "lat": d["lat"], "lng": d["lng"]})
        if not created:
            merged = row.aliases + [a for a in d["aliases"] if a not in row.aliases]
            if merged != row.aliases:
                row.aliases = merged
                row.save(update_fields=["aliases"])
    for name, d in LANDMARKS.items():
        row, created = Landmark.objects.get_or_create(
            name=name, defaults={"aliases": d["aliases"], "lat": d.get("lat"), "lng": d.get("lng"),
                                 "verified": d.get("verified", False)})
        if not created:
            merged = row.aliases + [a for a in d["aliases"] if a not in row.aliases]
            if merged != row.aliases:
                row.aliases = merged
                row.save(update_fields=["aliases"])
    reload_dictionaries()
    return {"districts": District.objects.count(), "landmarks": Landmark.objects.count()}


def _match_field(text):
    t = norm_text(text)
    if not t:
        return ""
    tables = _tables()
    if t in tables.alias:
        return tables.alias[t]
    hit = tables.safe.search(t) if tables.safe else None
    if hit:
        return tables.alias[hit.group(0)]
    core = re.sub(r"\s+", " ", _MARKERS.sub(" ", t)).strip()
    if core in tables.alias:
        return tables.alias[core]
    if len(core) >= 4 and not core[0].isdigit():
        best = process.extractOne(core, tables.fuzzy, scorer=fuzz.ratio, score_cutoff=FUZZY_DISTRICT_CUTOFF)
        if best:
            return tables.alias[best[0]]
    return ""


@lru_cache(maxsize=100_000)
def _district(district, address, description):
    found = _match_field(district)
    if found:
        return found
    tables = _tables()
    for piece in address.split(","):
        t = norm_text(piece)
        if t in tables.alias:
            return tables.alias[t]
    for text in (address, description):
        t = norm_text(text)
        hit = tables.safe.search(t) if tables.safe and t else None
        if hit:
            return tables.alias[hit.group(0)]
    return ""


def normalize_district(district="", address="", description=""):
    """Название района по полю района, адресу и описанию; пустая строка, если район незнаком.

    Неточное сравнение только для короткого поля района: в адресах и описаниях оно путало бы улицы с районами.
    """
    return _district(str(district or ""), str(address or ""), str(description or ""))


@lru_cache(maxsize=50_000)
def find_landmark(text):
    """Ориентир в тексте: {"name", "lat", "lng", "district"} или None."""
    tables = _tables()
    t = norm_text(text)
    hit = tables.mark_re.search(t) if tables.mark_re and t else None
    if not hit:
        return None
    name = tables.mark[hit.group(0)]
    d = tables.landmarks[name]
    return {"name": name, "lat": d.get("lat"), "lng": d.get("lng"), "district": d.get("district", "")}


# --- адреса
_CITY_PART = re.compile(r"^(?:г\.?\s*|город\s+)?бишкек$|^кыргыз(?:стан|ская республика)$|^чуйская обл", re.I)
_SETTLEMENT = re.compile(r"^(?:с\.|село\s|пос\.|поселок\s|посёлок\s|п\.\s|пгт\b)|\bобл(?:асть|\.)|\bконтур\b", re.I)
_NEAR = re.compile(r"\b(?:рядом|возле|около|недалеко|неподалеку|неподалёку|напротив|вблизи|в районе|район[еа]?|р-не?)\b",
                   re.I)
_NOT_ADDRESS = re.compile(r"^(?:нет|не указан\w*|без адреса|уточн\w+.*|договорн\w+)$", re.I)
_MARK_START = re.compile(r"^(?:ул(?:ица)?|пр(?:осп(?:ект)?|-т)?|бульв(?:ар)?|б-р)(?:\.\s*|\s+)", re.I)
_MARK_END = re.compile(r"\s+(?:ул(?:ица)?|пр(?:осп(?:ект)?|-т)?|бульв(?:ар)?|б-р)\.?$", re.I)
_LANE = re.compile(r"(?:^пер(?:еулок)?\.?\s+|\s+пер(?:еулок)?\.?$)", re.I)
_MKR = re.compile(r"\b(?:мкрн?|микрорайон|м-н)\b\.?", re.I)
_NUMBER = r"\d{1,4}\s?[а-яёa-z]?(?:\s?[/-]\s?\d{1,4}\s?[а-яёa-z]?)?"
_HOUSE = re.compile(rf"^(?:д\.?\s*|дом\s*|№\s*)?({_NUMBER})$", re.I)
_HOUSE_START = re.compile(rf"^(?:д\.?\s*|дом\s*|№\s*)?({_NUMBER})(?!\w)", re.I)
_HOUSE_END = re.compile(rf"^(.*?\D)\s+(?:д\.?\s*|дом\s*|№\s*)?({_NUMBER})$", re.I)
_FLAT = re.compile(r"[,\s]+кв(?:артира)?\.?\s*\d+\w*\s*$", re.I)
_ADMIN_AREA = re.compile(r"\bрайон$|\bр-н$", re.I)
_CROSS = re.compile(r"\s*/\s*(?=(?:ул\.?\s*)?[^\W\d_]{3})|\s+(?:угол|уг\.|пересекает|пересечение|на пересечении с)\s+"
                    r"|\s+-\s+", re.I)


def _house_value(value):
    """«12 А» -> «12а», «44 / 2» -> «44/2»; ноль и слова домом не считаются."""
    text = re.sub(r"\s+", "", str(value or "")).lower()
    return "" if not text or not text.lstrip("0") or text[0] == "0" else text


def _clean_house_field(value):
    text = str(value or "").strip()
    if not text:
        return ""
    first = re.split(r"[,;]| и ", text, maxsplit=1)[0].strip()
    m = _HOUSE.match(first)
    return _house_value(m.group(1)) if m else ""


def _title(text):
    text = re.sub(r"(?<=[а-яёa-z])(?=[А-ЯЁA-Z])", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ,.;").lower()
    return re.sub(r"(^|[\s-])([^\W\d_])", lambda m: m.group(1) + m.group(2).upper(), text)


def _street_key(text):
    return re.sub(r"[\W_]+", "", str(text).lower().replace("ё", "е"))


_STREET_KEYS = {}
for _name, _others in STREETS.items():
    for _a in [_name] + _others:
        _STREET_KEYS[_street_key(_a)] = _name


@lru_cache(maxsize=50_000)
def normalize_street(text):
    """Привести название улицы к одному написанию: без «ул.», с заглавной буквы, как в справочнике."""
    s = re.sub(r"(?<=[а-яёa-z])(?=[А-ЯЁA-Z])", " ", str(text or "")).strip(" ,.;")
    lane = bool(_LANE.search(s))
    s = _LANE.sub(" ", s)
    s = _MARK_END.sub("", _MARK_START.sub("", s)).strip(" ,.;")
    if not re.search(r"[^\W\d_]", s):
        return ""
    if _MKR.search(s):
        core = re.sub(r"\s+", " ", _MKR.sub(" ", s)).strip()
        return f"мкр {_title(core)}" if not core[:1].isdigit() else f"{core} мкр"
    key = _street_key(s)
    name = _STREET_KEYS.get(key)
    if not name and len(key) >= 6:
        best = process.extractOne(key, list(_STREET_KEYS), scorer=fuzz.ratio, score_cutoff=FUZZY_STREET_CUTOFF)
        name = _STREET_KEYS[best[0]] if best else None
    name = name or _title(s)
    return f"{name} пер." if lane else name


@lru_cache(maxsize=100_000)
def _parse_address(address, house_number):
    field = _clean_house_field(house_number)
    text = re.sub(r"\([^)]*\)?", " ", address)  # в скобках обычно ориентир: «(недалеко от Южных ворот)»
    text = re.sub(r"\s+", " ", text).strip(" ,.;")
    text = _CROSS.split(text, maxsplit=1)[0].strip(" ,.;")  # второе название в пересечении домом не считается
    text = _FLAT.sub("", text)
    parts = [p.strip(" .;") for p in text.split(",")]
    parts = [p for p in parts if p and not _CITY_PART.search(p)]
    if not parts or not re.search(r"[^\W\d_]", " ".join(parts)):
        return "", field
    if any(_SETTLEMENT.search(p) for p in parts):
        return "", ""
    # «Свердловский район, ул. Токтогула 12», «мкр Асанбай, ул. Токомбаева 5»: улица не обязательно идёт первой.
    parts = [p for p in parts if not _ADMIN_AREA.search(p)] or parts
    marked = next((i for i, p in enumerate(parts) if _MARK_START.search(p)), 0)
    parts = parts[marked:]
    head = parts[0]
    if _NEAR.search(head) or _NOT_ADDRESS.match(head):
        return "", ""

    inline = ""
    m = _HOUSE_END.match(head)
    if m and re.search(r"[^\W\d_]", m.group(1)):
        head, inline = m.group(1).strip(" ,."), _house_value(m.group(2))
    if not inline:
        for part in parts[1:]:
            m = _HOUSE_START.match(part)
            if m:
                inline = _house_value(m.group(1))
                break
    street = normalize_street(head)
    # Поле дома главнее адреса, кроме случая, когда в адресе тот же номер подробнее: 44 и 44/2.
    house = inline if inline and (not field or inline.startswith(field)) else field
    if house and street.startswith("мкр ") and is_area_name(f"{street[4:]} {house}"):
        return f"{street} {house}", ""  # «мкр Джал 23»: это название, номера дома здесь нет
    return street, house


def parse_address(address, house_number=None):
    """Вернуть (улица, дом). Пустая улица — улицы нет или это не улица; пустой дом — номера нет."""
    return _parse_address(str(address or ""), str(house_number or ""))


@lru_cache(maxsize=50_000)
def _area_name(text):
    t = norm_text(text)
    if not t:
        return False
    if _street_key(text) in _STREET_KEYS:  # бульвар Молодая Гвардия одновременно и район, и настоящая улица
        return False
    tables = _tables()
    return t in tables.alias or t in tables.mark


def is_area_name(text):
    """Название района или ориентира, а не улицы: «Джал», «Джал-23», «Вефа»."""
    return _area_name(str(text or ""))


def only_area(address):
    """Текст говорит о месте вообще, а не о доме: «рядом с Вефой», «район Ошского рынка»."""
    text = str(address or "")
    bare = text.strip(" ,.;")
    return bool(_NEAR.search(text) or _CITY_PART.search(bare) or find_landmark(text)) or is_area_name(text)


_UNITS = (r"(?!\s*-?\s*(?:этаж|эт\b|эт\.|комн|м2|м²|кв\b|кв\.|сом|\$|час|мин|лет|год|сот|сер|чел|мест|раз|шаг"
          r"|км|метр|м\b|тыс|млн|дол|usd|kgs|%))")
_TEXT_HOUSE = r"(\d{1,4}(?:\s?[/-]\s?\d{1,4})?[а-яёa-z]?)(?!-?\w)"  # «1-линия» и «7-я» не номер дома
_WORD = r"[^\W\d_][\w'-]*"
_MARKED = re.compile(
    r"(?<!\w)(ул(?:ица)?\.?|пр-т\.?|просп(?:ект)?\.?|пр\.|мкр\.?|микрорайон)(?:(?<=\.)|(?=\s))\s*"  # не «мкрне»
    rf"((?:[^\W\d_]\.\s*)?{_WORD}(?:\s+{_WORD}){{0,3}}?)\s*,?\s*(?:д\.?\s*|дом\s*|№\s*)?" + _TEXT_HOUSE + _UNITS, re.I)
_NOT_STREET = re.compile(r"\b(?:этаж\w*|эт|комн\w*|квартир\w*|район\w*|рядом|цена|сери\w+|дом\w*|метр\w*)\b", re.I)
_NUMBERED_MKR = re.compile(r"(?<!\w)(\d{1,2})\s*мкр\.?\s*,?\s*(?:д\.\s*|дом\s*|№\s*)?" + _TEXT_HOUSE + _UNITS, re.I)
_STREET_WORDS = sorted((a for name, others in STREETS.items() for a in [name] + others if len(a) >= 4),
                       key=len, reverse=True)
_KNOWN_STREET = re.compile(
    r"(?<!\w)(" + "|".join(re.escape(a).replace(r"\ ", r"[\s-]+").replace(r"\-", r"[\s-]+") for a in _STREET_WORDS)
    + r")\s*,?\s*(?:д\.\s*|дом\s*|№\s*)?" + _TEXT_HOUSE + _UNITS, re.I)


def address_from_text(text):
    """Улица и дом из описания. Нужен маркер улицы или улица из справочника: «Продаётся 2» адресом не считается."""
    text = str(text or "")
    for m in _MARKED.finditer(text):
        street, house = m.group(2).strip(), m.group(3)
        if _NOT_STREET.search(street) or is_area_name(f"{street} {house}"):  # «мкр Восток 5» — район, а не дом
            continue
        prefix = "мкр " if m.group(1).lower().startswith(("мкр", "микро")) else ""
        return f"{prefix}{street} {house}"
    m = _NUMBERED_MKR.search(text)
    if m:
        return f"{m.group(1)} мкр {m.group(2)}"
    m = _KNOWN_STREET.search(text)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    return ""


_STREET_ONLY = re.compile(
    r"(?<!\w)(ул(?:ица)?\.?|пр-т\.?|просп(?:ект)?\.?|пр\.|переул(?:ок)?\.?|пер\.|бульв(?:ар)?\.?|б-р\.?)(?:(?<=\.)|(?=\s))\s*"
    rf"((?:[^\W\d_]\.\s*)?{_WORD}(?:\s+{_WORD}){{0,2}})", re.I)


def street_from_text(text):
    """Улица без номера дома из текста: «ул. Киевская / Уметалиева», «на пр. Чуй». Только с явным маркером улицы."""
    for m in _STREET_ONLY.finditer(str(text or "")):
        name = re.split(r"\s+(?:и|угол|возле|рядом|около|напротив|район\w*|этаж\w*|комн\w*|дом\w*)\b", m.group(2), 1, flags=re.I)[0]
        name = name.strip(" ,.;")
        if len(name) >= 3 and not _NOT_STREET.search(name) and not is_area_name(name):
            return f"{m.group(1)} {name}"
    return ""


# --- числа, валюта, ремонт, материал
def parse_number(value):
    """Число из значения или текста: 85000, «85 000 $», «1 200,5», «1.200.000». Иначе None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value == value and abs(value) != float("inf") else None
    m = re.search(r"\d[\d\s .,]*", str(value))
    if not m:
        return None
    s = re.sub(r"[\s ]", "", m.group(0)).rstrip(".,")
    seps = re.findall(r"[.,]", s)
    if len(seps) > 1 and len(set(seps)) == 1:
        s = re.sub(r"[.,]", "", s)
    elif len(set(seps)) == 2:
        last = max(s.rfind("."), s.rfind(","))
        s = re.sub(r"[.,]", "", s[:last]) + "." + s[last + 1:]
    elif seps:
        whole, frac = re.split(r"[.,]", s)
        s = whole + frac if len(frac) == 3 and whole != "0" else f"{whole}.{frac}"
    try:
        return float(s)
    except ValueError:
        return None


def parse_int(value):
    number = parse_number(value)
    return int(number) if number is not None else None


_CURRENCY = {"usd": "USD", "$": "USD", "доллар": "USD", "долл": "USD", "у е": "USD", "kgs": "KGS", "сом": "KGS",
             "сомов": "KGS", "som": "KGS", "c": "KGS", "с": "KGS"}


def parse_currency(value):
    """USD или KGS; пустая строка — валюта неизвестна."""
    text = str(value or "").strip().lower()
    return _CURRENCY.get(text) or _CURRENCY.get(norm_text(text), "")


def parse_condition(text):
    t = norm_text(text)
    if not t:
        return "unknown"
    if "евро" in t or "дизайн" in t:
        return "euro"
    if re.search(r"\bпсо\b", t) or any(k in t for k in ("самоотдел", "чернов", "под отделку", "без отделк")):
        return "pso"
    if "достро" in t or "недостро" in t or "строящ" in t:
        return "unfinished"
    if any(k in t for k in ("хорош", "свеж", "отличн", "новый ремонт")):
        return "good"
    if any(k in t for k in ("средн", "косметич", "удовлетв", "требует", "требуется", "старый ремонт")):
        return "average"
    return "unknown"


def parse_material(text):
    t = norm_text(text)
    if not t:
        return "unknown"
    if "кирпич" in t:
        return "brick"
    if "панел" in t and "сэндвич" not in t:
        return "panel"
    if "монолит" in t:
        return "monolith"
    if "блок" in t or "блочн" in t:
        return "block"
    if any(k in t for k in ("дерев", "сэндвич", "каркас", "другое", "саман")):
        return "other"
    return "unknown"


def parse_complex(text):
    """Название жилого комплекса: ЖК «Роял»."""
    m = re.search(r"(?<!\w)ЖК\s*[«\"“']([^»\"”'\n]{2,60})[»\"”']", str(text or ""))
    return m.group(1).strip() if m else ""
