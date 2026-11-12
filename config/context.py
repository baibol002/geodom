from django.core.cache import cache
from django.db.utils import OperationalError, ProgrammingError

from .access import ADMIN_SECTIONS, PRO_SECTIONS, is_pro

# Посетителю — только то, что нужно, чтобы купить или снять жильё. Остальное в меню Pro и администратора.
NAV = [
    ("map", "Карта"),
    ("listings", "Объявления"),
    ("prices", "Цены по районам"),
    ("estimate", "Оценить квартиру"),
    ("ai_chat", "Помощник"),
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


def _asset_version():
    """Номер версии оформления — время изменения site.css. Меняется файл — меняется адрес, и браузер
    не может показать старую копию из кэша."""
    from django.conf import settings
    try:
        return int((settings.BASE_DIR / "static" / "site.css").stat().st_mtime)
    except OSError:
        return 0


def site(request):
    match = getattr(request, "resolver_match", None)
    current = match.url_name if match else ""
    section = (current or "").split("_")[0]
    aliases = {"listing": "listings", "report": "reports", "queue": "quality", "ai": "estimate", "chat": "ai_chat", "my": "listings"}
    if current in ("ai_chat", "ai_camera"):
        section = "ai_chat"
    current_section = aliases.get(section, section)
    user = getattr(request, "user", None)
    pro = bool(user and is_pro(user))
    session = getattr(request, "session", None)
    compare_ids = [int(v) for v in (session.get("compare", []) if session is not None else []) if str(v).isdigit()]
    return {"asset_v": _asset_version(), "nav": NAV, "nav_current": current_section, "data_as_of": _data_as_of(), "demo_mode": _demo_mode(),
            "compare_ids": compare_ids,
            "is_pro": pro, "pro_menu": [(n, label) for n, label, _ in PRO_SECTIONS],
            "admin_menu": [(n, label) for n, label, _ in ADMIN_SECTIONS] if user and user.is_staff else [],
            "in_pro": current_section in {n for n, _, _ in PRO_SECTIONS},
            "in_admin": current_section in {n for n, _, _ in ADMIN_SECTIONS}}
