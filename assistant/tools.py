"""Инструменты GeoDom AI. Модель решает, какой вызвать; данные берутся только из базы и своих моделей."""
from django.conf import settings
from django.db.models import Avg

from realty import normalize
from realty.models import District
from realty.selectors import clean_qs

from . import dialog, renovation, vision

SCHEMAS = [
    {"type": "function", "function": {
        "name": "search_listings",
        "description": "Найти объявления в базе GeoDom по условиям из диалога. Цены в долларах США.",
        "parameters": {"type": "object", "properties": {
            "deal": {"type": "string", "enum": ["sale", "rent"], "description": "sale — купить, rent — снять"},
            "property_type": {"type": "string", "enum": ["apartment", "house"]},
            "rooms": {"type": "integer", "description": "число комнат"},
            "price_max": {"type": "number", "description": "максимальная цена в долларах (аренда — в месяц)"},
            "price_min": {"type": "number"},
            "district": {"type": "string", "description": "район Бишкека, например Джал, Центр, Асанбай"},
            "area_min": {"type": "number", "description": "минимальная площадь, м²"},
            "condition": {"type": "array", "items": {"type": "string", "enum": ["pso", "average", "good", "euro"]},
                          "description": "ремонт: pso — черновая/ПСО, average — средний, good — хороший, euro — евроремонт"},
            "material": {"type": "array", "items": {"type": "string", "enum": ["brick", "panel", "monolith"]}},
            "not_first_floor": {"type": "boolean", "description": "не первый этаж"}}}}},
    {"type": "function", "function": {
        "name": "estimate_price",
        "description": "Оценить справедливую цену квартиры или дома своей моделью GeoDom. Возвращает цену и диапазон в долларах.",
        "parameters": {"type": "object", "required": ["area"], "properties": {
            "area": {"type": "number", "description": "площадь, м²"},
            "deal": {"type": "string", "enum": ["sale", "rent"]},
            "property_type": {"type": "string", "enum": ["apartment", "house"]},
            "rooms": {"type": "integer"}, "floor": {"type": "integer"}, "floors_total": {"type": "integer"},
            "district": {"type": "string"},
            "condition": {"type": "string", "enum": ["pso", "average", "good", "euro", "unknown"]}}}}},
    {"type": "function", "function": {
        "name": "market_stats",
        "description": "Цены рынка по району или по городу: медиана цены за м², разброс, число объявлений и прогноз на 1, 3, 6 месяцев.",
        "parameters": {"type": "object", "properties": {
            "district": {"type": "string", "description": "район; пусто — весь Бишкек"},
            "deal": {"type": "string", "enum": ["sale", "rent"]},
            "property_type": {"type": "string", "enum": ["apartment", "house"]},
            "rooms": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "analyze_photo",
        "description": "Определить состояние ремонта по фото, которое пользователь приложил к сообщению.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "generate_renovation",
        "description": "Показать, как квартира с приложенного фото может выглядеть после ремонта. Картинка генерируется.",
        "parameters": {"type": "object", "properties": {
            "style": {"type": "string", "description": "стиль ремонта: например «современный светлый», «скандинавский»"}}}}},
    {"type": "function", "function": {
        "name": "renovation_cost",
        "description": "Сколько стоит ремонт под ключ с материалами в Бишкеке для площади в м². Если площадь не названа, сначала спроси её.",
        "parameters": {"type": "object", "properties": {
            "area": {"type": "number", "description": "площадь помещения, м²"},
            "level": {"type": "string", "enum": ["cosmetic", "euro", "premium"],
                      "description": "cosmetic — косметический/эконом, euro — евроремонт/стандарт, premium — дорогая дизайнерская отделка"}},
            "required": ["area"]}}},
]
# Ремонт под ключ с материалами, сом за м². Источник: Economist.kg, «Ремонт квартиры в Кыргызстане: как рассчитать
# смету и не переплатить», 10.09.2026 (данные местных сервисов и строительных компаний Бишкека). «Евроремонт» —
# наше соответствие стандартной отделке из статьи.
RENOVATION_KGS_M2 = {"cosmetic": (12000, 18000), "euro": (20000, 35000), "premium": (40000, 80000)}
RENOVATION_LABELS = {"cosmetic": "косметический ремонт", "euro": "евроремонт", "premium": "дорогая дизайнерская отделка"}
RENOVATION_SOURCE = "Economist.kg, 10.09.2026: цены ремонта под ключ с материалами в Бишкеке"
SEARCH_LIMIT = 5


def _district(name):
    if not name:
        return ""
    return normalize.normalize_district(name, "", "") or ""


def _point(district):
    """Центр района из справочника, иначе средняя точка его объявлений, иначе центр города."""
    row = District.objects.filter(name=district).values("lat", "lng").first() if district else None
    if row and row["lat"]:
        return row["lat"], row["lng"]
    mean = clean_qs().filter(district=district).aggregate(lat=Avg("lat"), lng=Avg("lng")) if district else {}
    if mean.get("lat"):
        return mean["lat"], mean["lng"]
    return settings.CITY_CENTER


RENT_BUDGET_BELOW = 5000  # бюджет ниже этого — аренда в месяц, выше — покупка


def search_listings(deal=None, property_type=None, rooms=None, price_max=None, price_min=None, district=None, area_min=None,
                    condition=None, material=None, not_first_floor=False):
    qs = clean_qs()
    if condition:
        qs = qs.filter(condition__in=[condition] if isinstance(condition, str) else condition)
    if material:
        qs = qs.filter(material__in=[material] if isinstance(material, str) else material)
    if not_first_floor:
        qs = qs.exclude(floor=1)
    if deal not in ("sale", "rent"):
        # Продажу с арендой не смешиваем: сделку подсказывает бюджет (90 000 — покупка, 500 — аренда), иначе покупка.
        budget = float(price_max or price_min or 0)
        deal = "rent" if 0 < budget < RENT_BUDGET_BELOW else "sale"
    qs = qs.filter(deal_type=deal)
    if property_type in ("apartment", "house"):
        qs = qs.filter(property_type=property_type)
    if rooms:
        qs = qs.filter(rooms__gte=4) if int(rooms) >= 4 else qs.filter(rooms=int(rooms))
    if price_max:
        qs = qs.filter(price_usd__lte=float(price_max))
    if price_min:
        qs = qs.filter(price_usd__gte=float(price_min))
    if area_min:
        qs = qs.filter(area__gte=float(area_min))
    name = _district(district)
    if name:
        qs = qs.filter(district=name)
    total = qs.count()
    ids = list(qs.order_by("est_diff_pct", "-published_at").values_list("pk", flat=True)[:SEARCH_LIMIT])
    cards = dialog.cards(dialog.new_state(), ids)
    found = [{"id": c["id"], "address": c["title"], "district": c["district"], "rooms": c["rooms"], "area": c["area"],
              "price_usd": round(c["price_usd"]), "vs_model": c["est_label"], "url": c["url"]} for c in cards]
    return {"total": total, "shown": found, "district_used": name or None}, cards


def estimate_price(area, deal="sale", property_type="apartment", rooms=None, floor=None, floors_total=None,
                   district=None, condition="unknown"):
    from pricing.service import ValuationError, predict_price
    name = _district(district)
    lat, lng = _point(name)
    try:
        r = predict_price(float(area), lat, lng, deal=deal or "sale", ptype=property_type or "apartment", rooms=rooms,
                          floor=floor, floors_total=floors_total, condition=condition or "unknown")
    except ValuationError as e:
        return {"error": e.message}
    return {"price_usd": round(r["total"]), "range_usd": [round(r["low"]), round(r["high"])], "per_m2_usd": round(r["ppm2"]),
            # точка района приблизительная, поэтому называем район, о котором спросили
            "district": name or r["district"], "note": "оценка модели GeoDom, не гарантия цены"}


def market_stats(district=None, deal="sale", property_type=None, rooms=None):
    from warehouse.models import FactForecast
    deal = deal if deal in ("sale", "rent") else "sale"
    place = _district(district) or settings.CITY_NAME
    group = "all" if not rooms else ("4+" if int(rooms) >= 4 else str(int(rooms)))
    row = dialog._place_price(place, deal, property_type or "all", group)
    unit = "$/м² в месяц" if deal == "rent" else "$/м²"
    out = {"place": place, "deal": deal, "unit": unit, "note": "цены предложения из объявлений, не сделок"}
    if district and place == settings.CITY_NAME:
        out["warning"] = f"район «{district}» не найден, показан весь город"
    if not row or row.count < 5:
        out["error"] = "по этому месту мало объявлений для статистики"
    else:
        out.update(median_per_m2=round(row.median_ppm2), p25=round(row.p25), p75=round(row.p75),
                   median_price_usd=round(row.median_price), median_area=round(row.median_area), listings=row.count)
    scope = "city" if place == settings.CITY_NAME else "district"
    forecast = FactForecast.objects.filter(scope=scope, key=place, deal_type=deal, horizon__in=(1, 3, 6)).order_by("horizon")
    out["forecast"] = [{"months": f.horizon, "per_m2": round(f.ppm2_pred), "low": round(f.ppm2_low), "high": round(f.ppm2_high)}
                       for f in forecast]
    return out


def analyze_photo(photo):
    if photo is None:
        return {"error": "К сообщению не приложено фото."}
    try:
        r = vision.classify(photo)
    except vision.Unavailable as e:
        return {"error": str(e)}
    result = {"condition": r["label"], "confidence_pct": round(r["confidence"] * 100)}
    if r.get("outside"):
        result["note"] = "на фото дом снаружи: ремонт внутри по нему виден плохо"
    return result


def generate_renovation(photo, style=""):
    if photo is None:
        return {"error": "Чтобы показать ремонт, приложите фото комнаты."}, None
    try:
        url = renovation.generate(photo, style)
    except renovation.Unavailable as e:
        return {"error": str(e)}, None
    return {"image": url, "note": "картинка сгенерирована"}, url


def renovation_cost(area=None, level="euro"):
    from django.utils import timezone

    from realty.validator import usd_rate
    level = level if level in RENOVATION_KGS_M2 else "euro"
    try:
        area = float(area)
    except (TypeError, ValueError):
        return {"error": "нужна площадь помещения в м²"}
    if not 1 <= area <= 1000:
        return {"error": "площадь должна быть от 1 до 1000 м²"}
    low, high = RENOVATION_KGS_M2[level]
    rate = usd_rate(timezone.localdate())
    return {"level": RENOVATION_LABELS[level], "area": round(area, 1), "per_m2_kgs": [low, high],
            "total_kgs": [round(area * low, -3), round(area * high, -3)],
            "total_usd": [round(area * low / rate, -1), round(area * high / rate, -1)],
            "note": "ориентир по рынку, точную сумму даст смета подрядчика; заложите резерв 10–15%",
            "source": RENOVATION_SOURCE}


def _money(value):
    return f"{round(value):,}".replace(",", " ")


def cost_text(r):
    """Ответ про стоимость ремонта. Собирает программа, а не модель: так цифры не перепутаются."""
    lo, hi = r["total_kgs"]
    ulo, uhi = r["total_usd"]
    return (f"{r['level'].capitalize()} {_money(r['area'])} м² под ключ с материалами в Бишкеке обойдётся примерно в "
            f"{_money(lo / 1000)}–{_money(hi / 1000)} тыс. сом (около ${_money(ulo)}–{_money(uhi)}). "
            f"Это ориентир по рынку ({_money(r['per_m2_kgs'][0])}–{_money(r['per_m2_kgs'][1])} сом за м²): "
            "точную сумму даст смета подрядчика, заложите резерв 10–15%.")

def run(name, args, photo=None):
    """Выполнить инструмент. Вернуть (результат для модели, карточки, картинка)."""
    args = {k: v for k, v in (args or {}).items() if v not in (None, "")}
    try:
        if name == "search_listings":
            result, cards = search_listings(**args)
            return result, cards, None
        if name == "estimate_price":
            return estimate_price(**args), [], None
        if name == "market_stats":
            return market_stats(**args), [], None
        if name == "analyze_photo":
            return analyze_photo(photo), [], None
        if name == "generate_renovation":
            result, url = generate_renovation(photo, args.get("style", ""))
            return result, [], url
        if name == "renovation_cost":
            return renovation_cost(**args), [], None
    except (TypeError, ValueError) as e:
        return {"error": f"Неверные параметры: {e}"}, [], None
    return {"error": f"Инструмента {name} нет"}, [], None
