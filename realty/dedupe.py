"""Дубликаты, раздел 9 ТЗ. Шаг 1 (источник + внешний ID) выполняет upsert в cleaning, здесь шаги 2 и 3."""
import hashlib
from collections import defaultdict

from . import geo
from .models import Property, ReviewItem

PRICE_GAP = 0.07
DISPUTED_PRICE_GAP = 0.15
SAME_AREA_GAP = 0.02
CLOSE_AREA_GAP = 0.10
NEAR_CELLS = 1
CLOSE_CELLS = 3
MAX_DISPUTES_PER_LISTING = 3

_ROW_FIELDS = ("pk", "address", "source", "external_id", "deal_type", "property_type", "rooms", "area", "floor", "floors_total",
               "price_usd", "hex_r9", "district", "phone_hash", "fingerprint", "duplicate_of_id")


def fingerprint(row):
    key = (f"{row['deal_type']}|{row['property_type']}|{row.get('rooms')}|{round(row['area'])}"
           f"|{row.get('floor')}|{row.get('floors_total')}")
    return hashlib.sha1(key.encode()).hexdigest()[:40]


def _place(a, b):
    """near — та же или соседняя сота (тот же район, если координат нет); close — рядом; far — далеко."""
    if a.get("hex_r9") and b.get("hex_r9"):
        steps = geo.grid_distance(a["hex_r9"], b["hex_r9"])
        return "near" if steps <= NEAR_CELLS else "close" if steps <= CLOSE_CELLS else "far"
    return "near" if a.get("district") and a.get("district") == b.get("district") else "far"


def classify_pair(a, b):
    """Что можно сказать о паре: "duplicate", "disputed" (совпало не всё, решит человек) или None."""
    if a["deal_type"] != b["deal_type"] or a["property_type"] != b["property_type"]:
        return None
    price_gap = abs(a["price_usd"] / b["price_usd"] - 1)
    if price_gap > DISPUTED_PRICE_GAP:
        return None
    same_print = (a.get("fingerprint") or fingerprint(a)) == (b.get("fingerprint") or fingerprint(b))
    place = _place(a, b)
    if same_print and price_gap <= PRICE_GAP and place == "near":
        return "duplicate"

    same_rooms = a.get("rooms") == b.get("rooms")
    area_gap = abs(a["area"] / b["area"] - 1)
    floors_differ = a.get("floor") is not None and b.get("floor") is not None and a["floor"] != b["floor"]
    if a.get("phone_hash") and a["phone_hash"] == b.get("phone_hash") and price_gap <= PRICE_GAP and same_rooms:
        # Застройщик продаёт много квартир с одного телефона: другой этаж — другая квартира (видно на реальной выборке),
        # а одинаковая площадь по другому адресу — другой дом, поэтому склеивать такую пару автоматически нельзя.
        if floors_differ:
            return None
        other_house = a.get("address") and b.get("address") and a["address"] != b["address"]
        if area_gap <= SAME_AREA_GAP and not other_house:
            return "duplicate" if place != "far" or a.get("district") == b.get("district") else "disputed"
        return "disputed" if area_gap <= CLOSE_AREA_GAP and place != "far" else None
    if same_print and (place == "near" or (place == "close" and price_gap <= PRICE_GAP)):
        return "disputed"
    # Разные этажи одного дома — разные квартиры. Спорно только то, что могло совпасть целиком.
    if place == "near" and price_gap <= PRICE_GAP and same_rooms and area_gap <= SAME_AREA_GAP and not floors_differ:
        return "disputed"
    return None


def pair_key(a, b):
    """Ключ пары не зависит от порядка и от номеров строк: база пересобирается из bronze."""
    left, right = sorted((f"{a['source']}:{a['external_id']}", f"{b['source']}:{b['external_id']}"))
    return f"duplicate:{left}|{right}"[:200]


def run(dirty_ids):
    """Проверить новые и изменившиеся объявления против более ранних активных.

    Дубликат не удаляется: duplicate_of указывает на более раннюю запись. Если оригинал снят, его дубликаты
    проверяются заново, иначе они выпадут из расчётов вместе с ним.
    """
    orphans = list(Property.objects.filter(is_active=True, duplicate_of__is_active=False)
                   .values_list("pk", flat=True))
    if orphans:
        Property.objects.filter(pk__in=orphans).update(duplicate_of=None)
    dirty = set(dirty_ids) | set(orphans)
    decided = dict(ReviewItem.objects.filter(kind="duplicate").exclude(status="open").values_list("key", "status"))

    rows = Property.objects.filter(is_active=True).order_by("first_seen_at", "pk").values(*_ROW_FIELDS)
    by_print, by_phone, by_cell = defaultdict(list), defaultdict(list), defaultdict(list)
    changes, disputes = [], []
    for row in rows:
        if row["pk"] in dirty:
            kind = (row["deal_type"], row["property_type"])
            seen, found, argued = set(), None, []
            candidates = list(by_print.get(row["fingerprint"], []))
            if row["phone_hash"]:
                candidates += by_phone.get((row["phone_hash"], *kind), [])
            if row["hex_r9"]:
                for cell in geo.neighbors(row["hex_r9"], NEAR_CELLS):
                    candidates += by_cell.get((cell, *kind), [])
            elif row["district"]:
                candidates += by_cell.get((row["district"], *kind), [])
            for other in candidates:
                if other["pk"] in seen:
                    continue
                seen.add(other["pk"])
                verdict = classify_pair(row, other)
                key = pair_key(row, other) if verdict or decided else ""
                if decided.get(key) == "rejected":
                    continue
                if verdict == "duplicate" or decided.get(key) == "confirmed":
                    found = other
                    break
                if verdict == "disputed":
                    argued.append(other)
            new_link = found["pk"] if found else None
            if new_link != row["duplicate_of_id"]:
                changes.append(Property(pk=row["pk"], duplicate_of_id=new_link))
                row["duplicate_of_id"] = new_link
            if not found:
                disputes += [(row, other) for other in argued[:MAX_DISPUTES_PER_LISTING]]
        if row["duplicate_of_id"] is None:
            by_print[row["fingerprint"]].append(row)
            if row["phone_hash"]:
                by_phone[(row["phone_hash"], row["deal_type"], row["property_type"])].append(row)
            place = row["hex_r9"] or row["district"]
            if place:
                by_cell[(place, row["deal_type"], row["property_type"])].append(row)

    if changes:
        Property.objects.bulk_update(changes, ["duplicate_of"], batch_size=300)
    ReviewItem.objects.bulk_create(
        [ReviewItem(kind="duplicate", key=pair_key(a, b), property_id=a["pk"], other_id=b["pk"],
                    payload={"source": a["source"], "external_id": a["external_id"],
                             "other_source": b["source"], "other_external_id": b["external_id"],
                             "price": [a["price_usd"], b["price_usd"]], "area": [a["area"], b["area"]],
                             "floor": [a["floor"], b["floor"]], "floors_total": [a["floors_total"], b["floors_total"]]})
         for a, b in disputes], ignore_conflicts=True, batch_size=300)
    return {"duplicate_links": sum(1 for c in changes if c.duplicate_of_id), "disputed": len(disputes)}
