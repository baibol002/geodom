"""Кэш готовых страниц для гостей. Дашборды читают витрины, а витрины меняются только при пересчёте данных."""
from functools import wraps

from django.conf import settings
from django.core.cache import cache

_GENERATION = "map:generation"  # тот же ключ сбрасывает realty.maps.invalidate() после любой правки данных


def _personal(request):
    """У гостя есть своё состояние: список сравнения или сообщение после действия. Такую страницу не кэшируем,
    иначе другой гость увидит чужое. len() у хранилища сообщений не помечает их прочитанными."""
    session = getattr(request, "session", None)
    storage = getattr(request, "_messages", None)
    return bool((session is not None and session.get("compare")) or (storage is not None and len(storage)))


def for_guests(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        seconds = settings.PAGE_CACHE_SECONDS
        if (not seconds or request.method != "GET" or request.user.is_authenticated or request.GET.get("format")
                or _personal(request)):
            return view(request, *args, **kwargs)
        from .context import _asset_version  # новое оформление — новые страницы, а не копии со старой разметкой
        key = f"page:{cache.get(_GENERATION, 0)}:{_asset_version()}:{request.get_full_path()}"
        response = cache.get(key)
        if response is None:
            response = view(request, *args, **kwargs)
            if response.status_code == 200 and not response.streaming:
                cache.set(key, response, seconds)
        return response
    return wrapper
