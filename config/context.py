from django.core.cache import cache
from django.db.utils import OperationalError, ProgrammingError

NAV = [
    ("map", "Карта"),
    ("listings", "Объявления"),
    ("market", "Рынок"),
    ("forecast", "Прогноз"),
    ("build", "Стройка"),
    ("ai", "ИИ-помощник"),
    ("reports", "Отчёты"),
    ("quality", "Качество"),
    ("models", "Модели"),
]


def _data_as_of():
    def load():
        from warehouse.marts import latest_date
        try:
            return latest_date()
        except (OperationalError, ProgrammingError):
            return None
    return cache.get_or_set("data_as_of", load, 60)


def _demo_mode():
    def load():
        from realty.models import Property
        try:
            return Property.objects.filter(source="demo").exists()
        except (OperationalError, ProgrammingError):
            return False
    return cache.get_or_set("demo_mode", load, 60)


def site(request):
    match = getattr(request, "resolver_match", None)
    current = match.url_name if match else ""
    section = (current or "").split("_")[0]
    aliases = {"listing": "listings", "report": "reports", "queue": "quality", "estimate": "ai", "chat": "ai", "my": "listings"}
    return {"nav": NAV, "nav_current": aliases.get(section, section), "data_as_of": _data_as_of(),
            "demo_mode": _demo_mode()}
