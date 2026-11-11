"""Стоимость строительства частного дома.

Объёмы материалов считаются по простой геометрии дома, допущения перечислены в ASSUMPTIONS и показываются на странице.
Цены берутся из BuildPrice (открытые источники с датой) или из рядов цен, которые загрузил администратор.
Этапы, для которых открытых цен нет (окна, инженерия, отделка), человек вписывает сам: иначе их в итоге нет.
"""
import math

from warehouse.models import FactMaterialPrice

from .models import BuildPrice

WALLS = {
    "brick": {"label": "Кирпич", "outer": 0.38, "inner": 0.25, "price": "brick", "per_m3": 394, "mortar": 0.24,
              "labor": "laying"},
    "block": {"label": "Блок 390×190×190", "outer": 0.39, "inner": 0.19, "price": "block", "per_m3": 62.5, "mortar": 0.1,
              "labor": "block_laying"},
}
ASSUMPTIONS = [
    ("height", 3.0, "Высота этажа, м"),
    ("openings", 0.18, "Доля окон и дверей в площади наружных стен"),
    ("inner_share", 0.5, "Длина несущих внутренних стен от периметра"),
    ("strip_width", 0.5, "Ширина ленточного фундамента, м"),
    ("strip_depth", 1.2, "Глубина ленточного фундамента, м"),
    ("slab", 0.2, "Толщина монолитного перекрытия, м"),
    ("roof_factor", 1.3, "Площадь скатной кровли от площади застройки"),
    ("rebar_strip", 0.06, "Арматура в фундаменте, т на м³ бетона"),
    ("rebar_slab", 0.1, "Арматура в перекрытиях, т на м³ бетона"),
    ("cement_mortar", 0.25, "Цемент в кладочном растворе, т на м³"),
]
EXTRAS = [
    ("windows", "Окна и двери"), ("roof_work", "Кровельные работы и стропила"), ("concrete_work", "Бетонные работы"),
    ("engineering", "Инженерия: вода, канализация, свет, отопление, газ"), ("finishing", "Отделка"),
    ("project", "Проект и разрешения"), ("connection", "Подключение к сетям"),
]
# Ориентиры для сравнения: средняя фактическая стоимость 1 м², сом.
BENCHMARKS = [
    ("Частные дома по Кыргызстану, 2025", 27200, "Нацстатком в публикации Tazabek, 08.10.2026",
     "https://www.tazabek.kg/news:2547295"),
    ("Частные дома по Кыргызстану, 2024", 23800, "Нацстатком в публикации Tazabek, 08.10.2026",
     "https://www.tazabek.kg/news:2547295"),
    ("Всё жильё в Бишкеке, включая многоэтажное, I квартал 2025", 65250, "Нацстатком в обзоре ГАЗРКГК",
     "https://gosreg.gov.kg/ru/?p=6914"),
]
# Ряды, которые администратор загружает на странице «Материалы и ставки», и их единицы в BuildPrice.
SERIES_FOR_PRICE = {"brick": "brick", "concrete": "concrete", "rebar": "rebar", "cement": "cement"}


def prices():
    """{код: {name, unit, low, high, source, url, as_of}}. Свежая цена из загруженного ряда главнее найденной в источниках."""
    table = {p.code: {"name": p.name, "unit": p.unit, "low": p.low, "high": p.high, "source": p.source, "url": p.url,
                      "as_of": p.as_of} for p in BuildPrice.objects.all()}
    for series, code in SERIES_FOR_PRICE.items():
        row = (FactMaterialPrice.objects.filter(material__code=series).select_related("date")
               .order_by("-date__date").first())
        if row and code in table:
            table[code].update(low=row.price_kgs, high=row.price_kgs, source=row.source or "загружено администратором",
                               url="", as_of=row.date.date.strftime("%d.%m.%Y"))
    return table


def quantities(area, floors, wall):
    """Объёмы по дому с квадратным планом. Вернуть ({код цены: количество}, пояснения к расчёту)."""
    a = dict((k, v) for k, v, _ in ASSUMPTIONS)
    w = WALLS[wall]
    footprint = area / floors
    perimeter = 4 * math.sqrt(footprint)
    inner = a["inner_share"] * perimeter
    outer_wall = perimeter * a["height"] * floors * (1 - a["openings"])
    inner_wall = inner * a["height"] * floors
    masonry = outer_wall * w["outer"] + inner_wall * w["inner"]
    strip = (perimeter + inner) * a["strip_width"] * a["strip_depth"]
    slab = footprint * a["slab"] * floors
    amounts = {
        w["price"]: masonry * w["per_m3"],
        w["labor"]: masonry * w["per_m3"],
        "cement": masonry * w["mortar"] * a["cement_mortar"],
        "concrete": strip,
        "concrete_slab": slab,
        "rebar": strip * a["rebar_strip"] + slab * a["rebar_slab"],
        "roof": footprint * a["roof_factor"],
    }
    notes = [f"Площадь застройки {footprint:.0f} м², периметр {perimeter:.0f} м",
             f"Кладка {masonry:.0f} м³: наружные стены {w['outer']} м, внутренние {w['inner']} м",
             f"Фундамент {strip:.0f} м³, перекрытия {slab:.0f} м³"]
    return amounts, notes


def estimate(area, floors, wall, extras=None):
    """Смета: строки с количеством и ценой, чего не хватает, итог как диапазон «от и до» в сомах."""
    amounts, notes = quantities(area, floors, wall)
    table = prices()
    lines, missing = [], []
    for code, qty in amounts.items():
        p = table.get(code)
        if p is None or p["low"] is None:
            missing.append(p["name"] if p else code)
            continue
        lines.append({"code": code, "name": p["name"], "qty": qty, "unit": p["unit"], "low": qty * p["low"],
                      "high": qty * (p["high"] or p["low"]), "price_low": p["low"], "price_high": p["high"] or p["low"],
                      "source": p["source"], "url": p["url"], "as_of": p["as_of"]})
    given = [(dict(EXTRAS)[k], float(v)) for k, v in (extras or {}).items() if k in dict(EXTRAS) and v]
    for name, value in given:
        lines.append({"code": "extra", "name": name, "qty": None, "unit": "", "low": value, "high": value,
                      "source": "ваша сумма", "url": "", "as_of": ""})
    lines.sort(key=lambda r: -(r["low"] + r["high"]))
    low, high = sum(r["low"] for r in lines), sum(r["high"] for r in lines)
    not_given = [name for key, name in EXTRAS if not (extras or {}).get(key)]
    return {"lines": lines, "missing": missing, "not_given": not_given, "low": low, "high": high,
            "per_m2_low": low / area, "per_m2_high": high / area, "notes": notes, "wall": WALLS[wall]["label"]}
