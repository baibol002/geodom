"""Единый формат чисел на сайте. Библиотека подключена как builtin, {% load %} не нужен."""
from django import template

from config.charts import num as _num

register = template.Library()


@register.filter
def num(value, digits=0):
    """1234.5|num → «1 235», 1234.5|num:1 → «1 234,5», None → «—»."""
    if value in (None, ""):
        return "—"
    return _num(float(value), int(digits))


@register.filter
def usd(value):
    """81600|usd → «$81 600»."""
    if value in (None, ""):
        return "—"
    return "$" + _num(float(value))


@register.filter
def pct(value, digits=1):
    """12.34|pct → «12,3%»."""
    if value in (None, ""):
        return "—"
    return _num(float(value), int(digits)) + "%"


@register.filter
def spct(value, digits=0):
    """14.2|spct → «+14%», −3.1|spct → «−3%»."""
    if value in (None, ""):
        return "—"
    v = float(value)
    return ("+" if v > 0 else "") + _num(v, int(digits)) + "%"


@register.filter
def ppm2_unit(deal):
    """Единица цены за м²: у аренды она помесячная."""
    return "$/м² в мес" if deal == "rent" else "$/м²"


@register.filter
def get_item(mapping, key):
    return mapping.get(key) if mapping else None


@register.filter
def usd_from_kgs(value, rate):
    """Сомы в доллары по курсу."""
    try:
        return float(value) / float(rate)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


@register.filter
def price_color(ppm2, deal):
    """Цвет соты для цены за м²: зелёный — дешевле, красный — дороже среди объявлений той же сделки."""
    from realty.maps import price_color as color
    return color(ppm2, deal)


@register.filter
def range_to(low, high):
    """Диапазон сумм коротко: 1 015 437 и 1 287 327 дают «1,02–1,29 млн»."""
    try:
        low, high = float(low), float(high)
    except (TypeError, ValueError):
        return ""
    if high >= 1_000_000:
        return f"{low / 1e6:.2f}–{high / 1e6:.2f} млн".replace(".", ",")
    return f"{num(low)}–{num(high)}"


@register.filter
def mln(value):
    """Крупная сумма коротко: 18 917 289 даёт «18,92 млн»."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return ""
    return f"{value / 1e6:.2f} млн".replace(".", ",") if value >= 1_000_000 else num(value)


@register.filter
def absround(value):
    """−8.6|absround → 9: размер отклонения без знака."""
    try:
        return round(abs(float(value)))
    except (TypeError, ValueError):
        return ""


@register.filter
def kgs(value):
    """Доллары в сомы по последнему курсу Нацбанка: 67500|kgs → «5 903 000 сом» (до тысяч: это пересчёт, не цена)."""
    if value in (None, ""):
        return "—"
    from realty.market import usd_rate
    total = float(value) * usd_rate()[0]
    step = 1000 if total >= 100_000 else 10
    return _num(round(total / step) * step) + " сом"
