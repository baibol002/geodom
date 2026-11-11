"""Аналитик цен: одна функция для страницы, формы объявления, карточки и чата."""
from django.utils import timezone

from realty.validator import usd_rate

from .valuation import ValuationError, predict_one

__all__ = ["ValuationError", "predict_price"]


def predict_price(area, lat, lng, deal="sale", ptype="apartment", rooms=None, floor=None, floors_total=None,
                  condition="unknown", material="unknown", price=None, currency="USD"):
    """Справедливая цена с интервалом 80% и медианой соты. price — цена продавца, тогда считается отклонение от рынка.

    Цены в долларах. ValuationError, если для этой сделки нет рабочей модели.
    """
    r = predict_one({"area": area, "lat": lat, "lng": lng, "deal": deal, "ptype": ptype, "rooms": rooms, "floor": floor,
                     "floors_total": floors_total, "condition": condition, "material": material})
    result = {"ppm2": r["ppm2"], "total": r["total"], "low": r["total_low"], "high": r["total_high"],
              "hex_median": r["hex_median"], "district": r["district"], "version": r["version"],
              "contributions": r["contributions"], "price_usd": None, "diff_pct": None}
    if price:
        usd = float(price) if currency == "USD" else float(price) / usd_rate(timezone.localdate())
        result.update(price_usd=usd, diff_pct=(usd / r["total"] - 1) * 100)
    return result
