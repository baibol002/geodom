"""Данные отчётов: документы для защиты. Выводы формулируются здесь из настоящих данных; нет данных — так и написано.

Отчёты не дашборды: им разрешено посчитать по рабочей базе то, чего нет в витринах (например, долю приближённых районов).
"""
import json

from django.conf import settings
from django.db.models import Count, Max, Min
from django.utils import timezone

from config import charts
from config.charts import num
from pricing.models import ModelVersion
from realty.models import Property, ReviewItem

from . import dashboards as dash
from . import marts, quality as quality_store
from .dashboards import FEW, MIN_SAMPLE, Table, listings_word, month_text, price, spct
from .management.commands.pipeline import STEPS
from .models import (FactChatEvent, FactDistrictPriceDaily, FactHexPriceDaily, FactListingSnapshot, FactMacro,
                     FactMaterialPrice, FactMonthlyPrice, PipelineRun)

REPORTS = [
    ("market", "Итоги рынка", "Сколько просят за метр, где дороже и дешевле, что с арендой. Выводы посчитаны по объявлениям."),
    ("quality", "Что собрано и что отброшено", "Сколько объявлений просмотрено, сколько принято, почему остальные отброшены и что это значит."),
    ("models", "Модели", "Что обучали, с чем сравнивали, какие получились метрики и как сказывается способ деления данных."),
    ("limits", "Ограничения", "Размер выборки, длина истории, цены предложения, смещение выживших, разовый сбор и слабые места моделей."),
    ("how", "Как устроен проект", "Путь данных от источника до сайта, что делает каждое приложение, какие инструменты работают и сравнение pandas и Spark."),
]
PRO_REPORTS = {"market", "limits"}  # подписчику Pro; остальные отчёты служебные — только администратору


def visible_reports(user):
    return [r for r in REPORTS if user.is_staff or r[0] in PRO_REPORTS]


METRIC_LABELS = {"mae": "MAE", "mape": "MAPE, %", "r2": "R²", "coverage": "Покрытие интервала", "smape": "sMAPE", "mase": "MASE",
                 "macro_f1": "macro-F1", "slot_f1": "F1 слотов", "n": "Строк", "rows": "Строк", "n_test": "Строк в проверке",
                 "n_train": "Строк в обучении", "success": "Успешные диалоги"}
TOOLS = [
    ("База данных", "SQLite, один файл", "PostgreSQL 16 и PostGIS", "Схема dwh проверена на PostgreSQL 14. PostGIS не запускался: в доступном окружении его нет."),
    ("Кэш и сессии чата", "Память процесса", "Redis", "Простой запуск проверен; настройка REDIS_URL на настоящем Redis не проверялась."),
    ("Обработка", "pandas", "Spark", "На проверенных наборах витрины совпали. Spark запускался только на одной машине; на pandas 3 он сам предупреждает о неполной совместимости."),
    ("Озеро", "Папка, файлы Parquet", "Облачное хранилище", "Используется папка на диске: для такого объёма этого достаточно."),
    ("Запуск по расписанию", "Шаги конвейера вручную или по кнопке", "Airflow", "Шаги и журнал проверены через pipeline. Потоки описаны в dags/geodom.py и проверены тестом на подставных классах; сам Airflow здесь не запускался."),
    ("Эксперименты моделей", "Папка mlruns", "Сервер MLflow", "Запись в локальную папку; недоступность MLflow обучение не роняет."),
]
APPS = [
    ("config/", "Настройки, общие графики (charts.py), прокси подложки карты, меню."),
    ("realty/", "Объявления: сбор, единый валидатор, геослой, дубликаты, очистка, карта, список, карточка, админка."),
    ("warehouse/", "Озеро, хранилище dwh, витрины, внешние ряды, метрики качества, журнал потоков, дашборды, отчёты, очередь проверки."),
    ("pricing/", "Модели оценки объекта и прогноза по локации, версии моделей, страницы оценки, прогноза и моделей."),
    ("assistant/", "Чат: разбор запросов, диалог, подбор вариантов, корпус реплик и его проверка."),
    ("templates/, static/", "Шаблоны всех страниц, один файл стилей, шрифты и Leaflet. Других файлов JavaScript нет."),
    ("dags/", "Расписание задач для Airflow. Сам Airflow здесь не запускался, сайт работает без него."),
    ("Папка geodom-data", "Хранится отдельно от кода: база, озеро (bronze, silver), модели, журнал экспериментов, плитки карты."),
]
LAYERS = [
    ("bronze", "Сырые ответы источников без изменений, Parquet по дате и источнику.", "Можно пересобрать всё заново при исправлении ошибки, не обращаясь к сайту повторно."),
    ("silver", "Очищенные объявления: поля приведены, есть точность, H3, флаги качества, ссылка на оригинал дубликата.", "Единая таблица для расчётов. Сюда не попадает то, что не прошло правило адреса."),
    ("gold", "Таблицы dwh_*: звезда из фактов и измерений, витрины рынка по дням и месяцам.", "Сайт читает готовые агрегаты: страница строится быстро и не считает медианы на лету."),
]


def _filters(deal):
    return dash.parse({"deal": deal})


def _city_rows(f):
    return {r.property_type: r for r in FactDistrictPriceDaily.objects.filter(
        date_id=f.key, district=settings.CITY_NAME, deal_type=f.deal, rooms_group="all")} if f.key else {}


def _deal_findings(f):
    """Выводы по одной сделке. Каждое число прочитано из витрины, ничего не округляется в свою пользу."""
    unit, word = f.unit, "продажа" if f.deal == "sale" else "аренда"
    rows = _city_rows(f)
    total = rows.get("all")
    if not total:
        return [f"{word.capitalize()}: нет данных."]
    if total.count < MIN_SAMPLE:
        return [f"{word.capitalize()}: {listings_word(total.count)}, {FEW}."]
    out = [f"В расчёт вошло {listings_word(total.count)}. Медиана {price(total.median_ppm2)} {unit}, половина объявлений "
           f"лежит между {price(total.p25)} и {price(total.p75)} {unit}."]
    if f.deal == "rent" and total.median_price:
        out[0] += f" Типичная плата за объект: {num(total.median_price)} $ в месяц при площади {num(total.median_area, 1)} м²."
    elif total.median_price:
        out[0] += f" Типичная цена объекта: {num(total.median_price)} $ при площади {num(total.median_area, 1)} м²."
    districts = dash.district_rows(f)
    good = [r for r in districts if r.count >= MIN_SAMPLE]
    if len(good) >= 2:
        top, low = good[0], good[-1]
        out.append(f"Самый дорогой район: {top.district}, {price(top.median_ppm2)} {unit} ({listings_word(top.count)}). Самый доступный: "
                   f"{low.district}, {price(low.median_ppm2)} {unit} ({listings_word(low.count)}). Разница в {num(top.median_ppm2 / low.median_ppm2, 1)} раза.")
        wide = max(good, key=lambda r: (r.p75 - r.p25) / r.median_ppm2)
        out.append(f"Самый неоднородный район: {wide.district}, средняя половина объявлений от {price(wide.p25)} до {price(wide.p75)} {unit}: "
                   "медиане такого района доверять труднее всего.")
    skipped = len(districts) - len(good)
    if skipped:
        out.append(f"Районов с выборкой меньше 5 объявлений: {skipped}. В рейтинг они не вошли.")
    groups = {r.rooms_group: r for r in dash._districts_all_rooms(f) if r.rooms_group != "all"}
    if groups:
        main = max(groups.items(), key=lambda kv: kv[1].count)
        out.append(f"Больше всего предложений в группе «{dash.ROOMS.get(main[0], main[0])}»: {num(main[1].count)} из {num(total.count)}.")
    for code, label in (("apartment", "квартир"), ("house", "домов")):
        r = rows.get(code)
        if r and r.count >= MIN_SAMPLE:
            out.append(f"Медиана {label}: {price(r.median_ppm2)} {unit} ({listings_word(r.count)}).")
    series = dash.monthly(f.deal)
    valid = dash.complete(series["valid"], f.day)
    if len(valid) >= 2:
        change = 100 * (valid[-1]["median_ppm2"] / valid[0]["median_ppm2"] - 1)
        note = " Это предварительный ряд по датам публикации, со смещением выживших." if series["preliminary"] else ""
        out.append(f"С {month_text(valid[0]['month'])} по {month_text(valid[-1]['month'])} медиана изменилась на {spct(change)}.{note}")
    else:
        out.append("Динамику считать не из чего: полных месяцев с достаточной выборкой меньше двух.")
    return out


def _premium_finding(f):
    block = dash.premiums(f)
    lines = []
    for name, part in (("Ремонт", block["condition"]), ("Материал", block["material"])):
        if part.get("svg"):
            lines.append(f"{name}: {part['title']}.")
    return lines


def market():
    sale, rent = _filters("sale"), _filters("rent")
    if not sale.key:
        return {"empty": True, "tables": []}
    districts = dash.districts(sale)
    rent_districts = dash.districts(rent)
    tables = []
    for t, name in ((districts["table"], "Районы, продажа"), (rent_districts["table"], "Районы, аренда")):
        t.title, t.key = name, "districts_" + ("sale" if "прод" in name else "rent")
        tables.append(t)
    for f, name in ((sale, "продажа"), (rent, "аренда")):
        rooms = dash.market(f)["rooms"]["table"]
        rooms.title, rooms.key = f"Комнаты, {name}", f"rooms_{f.deal}"
        tables.append(rooms)
    sale_total, rent_total = _city_rows(sale).get("all"), _city_rows(rent).get("all")
    ratio = sale_total.count / rent_total.count if sale_total and rent_total and rent_total.count else None
    return {"empty": False, "day": sale.day, "sale": _deal_findings(sale) + _premium_finding(sale), "rent": _deal_findings(rent),
            "rating": districts["rating"], "rent_rating": rent_districts["rating"], "sale_table": districts["table"],
            "rent_table": rent_districts["table"], "ratio": ratio, "tables": tables, "sale_unit": sale.unit, "rent_unit": rent.unit,
            "viewed": (quality_store.get_quality() or {}).get("viewed"), "approx": dash._approx_note(),
            "basis_note": dash.monthly("sale")["preliminary"]}


def quality():
    data = dash.quality({})
    q = data.get("q")
    if not q:
        return {"empty": True, "tables": []}
    rejected = q["rejected"]["day"]
    reasons = sorted([r for r in rejected["reasons"] if r["count"]], key=lambda r: -r["count"])
    viewed, accepted = q["viewed"], q["accepted"]
    findings = [f"Просмотрено {listings_word(viewed)}. Принято {num(accepted)} ({num(100 * accepted / viewed, 1)}%), "
                f"отброшено {num(rejected['total'])} ({num(rejected['share'], 1)}%)." if viewed else "Просмотренных объявлений нет."]
    if reasons:
        top = reasons[:2]
        findings.append("Главные причины: " + "; ".join(f"«{r['label'].lower()}», {num(r['count'])} ({num(r['share'], 1)}%)" for r in top) + ".")
    address = sum(r["count"] for r in reasons if r["code"] in dash.ADDRESS_REASONS)
    if rejected["total"]:
        findings.append(f"Из-за правила адреса отброшено {num(address)} из {num(rejected['total'])} пропусков ({num(100 * address / rejected['total'], 1)}%). "
                        "Остальные пропуски связаны с ценой, площадью или неразборчивой записью.")
    for source, c in q["counts"].items():
        name = dict(Property.SOURCES).get(source, source)
        if c["viewed"]:
            findings.append(f"{name}: просмотрено {num(c['viewed'])}, принято {num(c['accepted'])} ({num(100 * c['accepted'] / c['viewed'], 1)}%).")
    if q["reliable_geo_share"] is not None:
        findings.append(f"Среди принятых: надёжные координаты у {num(q['reliable_geo_share'], 1)}% уникальных объявлений, "
                        f"дубликатов {num(q['duplicates_share'], 1)}%, выбросов {num(q['outliers_share'], 1)}%.")
    filled = [(k, v) for k, v in q["completeness"].items() if v is not None]
    if filled:
        words = {"price": "цена", "area": "площадь", "rooms": "комнаты", "floor": "этаж", "condition": "ремонт", "material": "материал"}
        k, v = min(filled, key=lambda x: x[1])
        findings.append(f"Хуже всего заполнено поле «{words[k]}»: {num(v, 1)}% принятых объявлений.")
    review = q["review_open"]
    labels = dict(ReviewItem.KINDS)
    findings.append("Ждут ручного решения: " + ", ".join(f"{labels[k].lower()}: {num(v)}" for k, v in review.items()) + ".")
    statuses = {row[-1] for row in data["drift"].rows}
    if statuses == {"мало данных"}:
        findings.append("Дрейф не проверен: для сравнения нужно не меньше 30 объявлений в каждом окне. Это не значит, что его нет.")
    tables = [data["reasons"]["table"], data["sources"], data["completeness"]["table"], data["queues"]]
    return {"empty": False, "day": data["day"], "findings": findings, "reasons": data["reasons"], "sources": data["sources"],
            "completeness": data["completeness"], "viewed": viewed, "accepted": accepted, "total": rejected["total"], "tables": tables,
            "threshold": settings.GEO_MAX_DISCREPANCY_M, "accept_share": 100 * accepted / viewed if viewed else None}


def _flatten(metrics, path=()):
    """Метрики версии лежат вложенными словарями; разворачиваем в строки, не привязываясь к одной структуре."""
    scalars = {k: v for k, v in metrics.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    if scalars:
        yield " / ".join(path) or "итог", scalars
    for k, v in metrics.items():
        if isinstance(v, dict):
            yield from _flatten(v, path + (k,))


def metric_table(key, title, metrics):
    rows = list(_flatten(metrics or {}))[:40]
    names = list(dict.fromkeys(k for _, part in rows for k in part))
    return Table(key, title, [("Что измерено", "text")] + [(METRIC_LABELS.get(n, n), "metric") for n in names],
                 [[label] + [part.get(n) for n in names] for label, part in rows])


def models():
    versions = list(ModelVersion.objects.order_by("kind", "deal_type", "-trained_at"))
    deal_names = dict(Property.DEALS)
    table = Table("versions", "Версии", [("Версия", "text"), ("Вид", "text"), ("Сделка", "text"), ("Алгоритм", "text"), ("Статус", "text"),
                                         ("Обучена", "date"), ("Данные", "text")],
                  [[v.version, v.get_kind_display(), deal_names.get(v.deal_type, "—"), v.algorithm, v.get_status_display(),
                    timezone.localtime(v.trained_at).date() if v.trained_at else None, v.data_version or "—"] for v in versions])
    current, seen = [], set()
    for v in sorted(versions, key=lambda v: v.status != "active"):
        slot = (v.kind, v.deal_type)
        if slot not in seen:
            seen.add(slot)
            current.append(v)
    blocks = []
    for v in sorted(current, key=lambda v: (v.kind, v.deal_type)):
        leak = {k: part for k, part in (v.metrics or {}).items() if "random" in str(k).lower() or "split" in str(k).lower()}
        importance = [x for x in (v.importances or []) if isinstance(x, (list, tuple)) and len(x) == 2][:10]
        blocks.append({
            "v": v, "deal": deal_names.get(v.deal_type, ""), "metrics": metric_table(f"m{v.pk}", "Метрики", v.metrics),
            "leak": metric_table(f"l{v.pk}", "Деление", leak) if leak else None,
            "svg": charts.ranked([str(x[0]) for x in importance], [float(x[1]) for x in importance], label="Важность признаков") if importance else None,
        })
    return {"versions": table, "blocks": blocks, "empty": not versions, "chat": _chat_events()}


def _chat_events():
    """Раздел 13: доля «не понял» и самые частые непонятые фразы. Имён в событиях нет."""
    total = FactChatEvent.objects.count()
    missed = FactChatEvent.objects.filter(understood=False)
    phrases = missed.exclude(text="").values_list("text").annotate(n=Count("id")).order_by("-n", "text")[:10]
    return {"total": total, "missed": missed.count(), "share": 100 * missed.count() / total if total else None,
            "sessions": FactChatEvent.objects.values("session_id").distinct().count(),
            "table": Table("chat", "Непонятые фразы", [("Фраза", "text"), ("Сколько раз", "int")], [list(x) for x in phrases])}


def _history():
    keys = FactListingSnapshot.objects.aggregate(a=Min("date_id"), b=Max("date_id"))
    days = FactListingSnapshot.objects.values("date_id").distinct().count()
    snapshot_months = FactMonthlyPrice.objects.filter(scope="city", basis="snapshot", key=settings.CITY_NAME, property_type="all", deal_type="sale", count__gte=MIN_SAMPLE).count()
    published_months = FactMonthlyPrice.objects.filter(scope="city", basis="published", key=settings.CITY_NAME, property_type="all", deal_type="sale", count__gte=MIN_SAMPLE).count()
    return {"days": days, "first": dash.key_to_date(keys["a"]) if keys["a"] else None, "last": dash.key_to_date(keys["b"]) if keys["b"] else None,
            "snapshot_months": snapshot_months, "published_months": published_months}


def limits():
    active = Property.objects.filter(is_active=True)
    unique = active.filter(duplicate_of__isnull=True)
    groups = {(r["deal_type"], r["property_type"]): r["n"] for r in unique.values("deal_type", "property_type").annotate(n=Count("id"))}
    deals, types = dict(Property.DEALS), dict(Property.TYPES)
    sizes = "; ".join(f"{deals[d].lower()}, {types[t].lower()}: {num(n)}" for (d, t), n in sorted(groups.items())) or "объявлений нет"
    missing = [types[t].lower() for t in types if not any(k[1] == t for k in groups)]
    history = _history()
    approx = unique.filter(district_approx=True).count()
    total = unique.count()
    q = quality_store.get_quality() or {}
    viewed, accepted = q.get("viewed"), q.get("accepted")
    runs = PipelineRun.objects.filter(task="ingest", status="success").values("run_date").distinct().count()
    versions = list(ModelVersion.objects.exclude(notes="").filter(status="active")[:6])
    material_rows = FactMaterialPrice.objects.count()
    macro_rows = FactMacro.objects.count()
    if history["days"] > 1:
        length = f"Снимков: {history['days']} дат, с {history['first']:%d.%m.%Y} по {history['last']:%d.%m.%Y}. Месяцев по снимкам: {history['snapshot_months']}."
    elif history["days"] == 1:
        length = f"Снимок один: {history['last']:%d.%m.%Y}. Месяцев по снимкам: {history['snapshot_months']}, по датам публикации: {history['published_months']}."
    else:
        length = "Снимков нет."
    rows = [
        ["Размер выборки", f"Уникальных активных объявлений: {num(total)} ({sizes})." + (f" Типов без данных: {', '.join(missing)}." if missing else ""),
         "Для квартир на продажу цифры устойчивее всего. По аренде и домам выводы осторожнее, в разрезах чаще встретится «мало данных»."],
        ["Длина истории", length,
         "Тренд, сезонность и дрейф по такой истории не проверить. Прогноз без проверки не публикуется."],
        ["Цены предложения, а не сделок", "Все цены взяты из объявлений. Данных о сделках в проекте нет.",
         "Цена сделки может быть ниже. Разрыв мы измерить не можем."],
        ["Смещение выживших", f"Месяцев в восстановленном ряду: {history['published_months']}. Ряд собран по датам публикации объявлений, активных на дату выборки.",
         "Быстро проданные и снятые объявления в прошлые месяцы не попали, поэтому ряд не описывает рынок тех месяцев полностью. Везде подписан как предварительный."],
        ["Правило адреса", (f"Просмотрено {num(viewed)}, принято {num(accepted)} ({num(100 * accepted / viewed, 1)}%)." if viewed else "Метрик ещё нет."),
         "Отброшены объявления без адреса, а при одной улице без дома — те, где точка продавца не у этой улицы. Если они дешевле или дороже остальных, выборка смещена; проверить это нельзя: без адреса нет и сопоставимых данных."],
        ["Приблизительные районы", f"Район определён приближённо у {num(approx)} из {num(total)} ({num(100 * approx / total, 0) if total else 0}%).",
         "Источник даёт номер района без подписи, поэтому район взят по соседним объявлениям. Проверка на реальной выборке с районом в тексте дала совпадение в 82% случаев. Рейтинг районов читайте как приблизительный."
         if approx else "Приближённых районов в этих данных нет."],
        ["Разовая выборка вместо ежедневного сбора", f"Дат с успешным сбором: {runs}. Включённых источников сейчас: {len(settings.ENABLED_SOURCES)}.",
         "Ежедневный сбор выключен. Срок экспозиции, снижения цены и настоящая динамика не накапливаются; свежесть данных со временем падает."],
        ["Условия сайтов", "Соглашения house.kg (п. 12.3, 14.1) и lalafo.kg (п. 2.21, 2.22.2) запрещают автоматический сбор без письменного разрешения.",
         "Разовую выборку для учебной защиты решил сделать владелец проекта, зная об этом запрете. Сырые данные не публикуются, фото не скачиваются, телефоны хранятся только хэшем. Для постоянной работы нужно письменное разрешение."],
        ["Материалы и ставки", f"Строк цен на материалы: {num(material_rows)}. Дат с курсом и ставками: {num(macro_rows)}.",
         "Если ряд короткий, признак выключен, а не заполнен выдуманными значениями. Корреляция с материалами показывает связь, а не причину."],
        ["Не проверено вручную", "Ручная проверка 200 адресов и 200 пар дубликатов из раздела 16 ТЗ не выполнялась. 500 реплик чата от живых людей не собраны.",
         "Точность правил адреса и дубликатов проверена только тестами и выборочно, метрики чата считаются на шаблонных и написанных вручную репликах."],
        ["Ручной ввод", "Администратор может добавлять объявления. В снимках после разового сбора объявления с сайтов переносятся без обновления: их актуальность подтверждена только на дату сбора.",
         "Рост базы делает цифры устойчивее, но не заменяет настоящую историю цен: цена старого объявления не обновляется сама."],
        ["Полная версия", "PostgreSQL с PostGIS, Redis, Airflow и кластер Spark на реальных данных не запускались.",
         "Архитектура рассчитана на них, но работающим подтверждён только простой запуск."],
    ]
    if versions:
        rows.append(["Слабые места моделей", " ".join(f"{v.version}: {v.notes[:400]}" for v in versions),
                     "Пометки сделаны при обучении. Подробности в отчёте о моделях. Оценка модели, не гарантия цены."])
    else:
        rows.append(["Слабые места моделей", "Рабочих версий с пометками нет." if ModelVersion.objects.exists() else "Модели ещё не обучены: нет данных.",
                     "Оценки и прогнозы нельзя считать проверенными, пока нет отчёта о моделях."])
    return {"rows": rows, "demo": Property.objects.filter(source="demo").exists()}


def _bench():
    path = settings.DATA_DIR / "bench.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    table = Table("bench", "Сравнение движков", [("Строк", "int"), ("Движок", "text"), ("Секунд", "metric"), ("Групп", "int"), ("Ядер", "int"), ("Дата", "text"), ("Ошибка", "text")],
                  [[r.get("rows"), r.get("engine"), r.get("seconds"), r.get("groups"), r.get("cores"), r.get("date") or "—", r.get("error") or "—"] for r in data.get("results", [])])
    return {"note": data.get("note", ""), "table": table}


def how():
    q = quality_store.get_quality() or {}
    day = marts.latest_date()
    snapshots = FactListingSnapshot.objects.count()
    rows_gold = snapshots + FactDistrictPriceDaily.objects.count() + FactHexPriceDaily.objects.count() + FactMonthlyPrice.objects.count()
    example, example_key = [], None
    if day:
        example_key = marts.date_key(day)
        example = list(FactDistrictPriceDaily.objects.filter(date_id=example_key, deal_type="sale", property_type="all", rooms_group="all", count__gte=MIN_SAMPLE)
                       .exclude(district=settings.CITY_NAME).order_by("-median_ppm2").values_list("district", "median_ppm2", "count")[:3])
    five = [
        ("Объём", f"Просмотрено объявлений за день: {num(q.get('viewed'))}. Строк в витринах: {num(rows_gold)}.",
         "Это не большие данные: всё помещается на одну машину. Важно другое: тот же код переключается на Spark и столбцовое озеро настройкой."),
        ("Скорость", "Конвейер рассчитан на запуск раз в сутки, каждый шаг идемпотентен за дату. Сейчас сбор выключен, данные получены разовой выборкой.",
         "Если шаг упадёт, сайт останется на прошлых данных и покажет их дату."),
        ("Разнообразие", "JSON внутри HTML у house.kg, JSON-лента lalafo.kg, XML Нацбанка, ручные CSV, свободный текст описаний и справочники.",
         "Все форматы приводит к одной записи единый валидатор."),
        ("Достоверность", f"Надёжные координаты: {num(q.get('reliable_geo_share'), 1)}%, дубликаты: {num(q.get('duplicates_share'), 1)}%, выбросы: {num(q.get('outliers_share'), 1)}%.",
         "Метрики считаются при каждой сборке, пропуски записаны с причиной, сомнительное идёт в очередь проверки."),
        ("Ценность", "Карта цен, оценка объекта, прогноз по локации, сравнение мест, чат-подбор.",
         "Каждая оценка подписана как оценка модели, а не гарантия цены."),
    ]
    steps = " → ".join(name for name, _ in STEPS)
    return {"tools": TOOLS, "apps": APPS, "layers": LAYERS, "five": five, "bench": _bench(), "steps": steps, "snapshots": snapshots, "gold": rows_gold,
            "example": example, "example_key": example_key, "cities": settings.CITY_NAME}


BUILDERS = {"market": market, "quality": quality, "models": models, "limits": limits, "how": how}
