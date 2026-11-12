"""Три уровня доступа: посетитель, подписка GeoDom Pro (застройщики и аналитики) и администратор.

Pro выдаёт администратор: группа «pro» в админке или кнопка в «Управлении» по заявке пользователя.
"""
from functools import wraps

from django.contrib.auth.models import Group
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render

PRO_GROUP = "pro"
REQUEST_GROUP = "pro-request"

# Что входит в Pro: ссылка, название, кому и зачем. Тот же список показывает страница подписки.
PRO_SECTIONS = [
    ("build", "Застройщику", "Сколько стоит построить дом и сколько за него дадут на рынке в выбранном месте."),
    ("market", "Рынок подробно", "Цены по сотам, влияние ремонта и материала, динамика, сравнение районов, выгрузка CSV."),
    ("forecast", "Прогноз цен", "Прогноз медианы на 1, 3 и 6 месяцев по городу, району или соте с интервалом и проверкой точности."),
    ("reports", "Отчёты", "Готовые аналитические отчёты: рынок, качество данных, точность моделей, ограничения."),
]
ADMIN_SECTIONS = [
    ("quality", "Качество данных", "Что принято и что отброшено при загрузке объявлений и почему."),
    ("models", "Модели", "Точность моделей оценки и прогноза на отложенных данных."),
    ("staff", "Управление", "Ввод и исправление объявлений, импорт таблицы, заявки на Pro."),
]


def is_pro(user):
    if not user.is_authenticated:
        return False
    if user.is_staff:
        return True
    cached = getattr(user, "_is_pro", None)
    if cached is None:
        cached = user._is_pro = user.groups.filter(name=PRO_GROUP).exists()
    return cached


def requested_pro(user):
    return user.is_authenticated and user.groups.filter(name=REQUEST_GROUP).exists()


def grant_pro(user):
    user.groups.add(Group.objects.get_or_create(name=PRO_GROUP)[0])
    user.groups.remove(*Group.objects.filter(name=REQUEST_GROUP))


def request_pro(user):
    user.groups.add(Group.objects.get_or_create(name=REQUEST_GROUP)[0])


def pro_required(view):
    """Раздел подписки: остальным показываем, что в нём есть и как получить доступ, а не ошибку."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if is_pro(request.user):
            return view(request, *args, **kwargs)
        return render(request, "pro/landing.html", {"locked": True, "sections": PRO_SECTIONS,
                                                    "requested": requested_pro(request.user)})
    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.user.is_staff:
            return view(request, *args, **kwargs)
        return redirect_to_login(request.get_full_path())
    return wrapper
