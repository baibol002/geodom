"""Хранилище: звезда из раздела 6 ТЗ. Таблицы имеют префикс dwh_; в PostgreSQL они лежат в схеме dwh."""
from django.db import models


class DimDate(models.Model):
    date_key = models.IntegerField(primary_key=True)  # ГГГГММДД
    date = models.DateField(unique=True)
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    day = models.PositiveSmallIntegerField()
    weekday = models.PositiveSmallIntegerField()

    class Meta:
        db_table = "dwh_dim_date"


class DimLocation(models.Model):
    hex_r7 = models.CharField(max_length=20, blank=True)
    hex_r8 = models.CharField(max_length=20, blank=True)
    hex_r9 = models.CharField(max_length=20, blank=True)
    district = models.CharField(max_length=80, blank=True)
    city = models.CharField(max_length=60)
    geo_precision = models.CharField(max_length=10)

    class Meta:
        db_table = "dwh_dim_location"
        unique_together = [("hex_r9", "hex_r8", "hex_r7", "district", "city", "geo_precision")]


class DimProperty(models.Model):
    property_type = models.CharField(max_length=12)
    rooms_group = models.CharField(max_length=4)  # 1, 2, 3, 4+, -
    floor_group = models.CharField(max_length=10)  # первый, средний, последний, -
    condition = models.CharField(max_length=10)
    material = models.CharField(max_length=10)
    builder = models.CharField(max_length=120, blank=True)
    complex_name = models.CharField(max_length=120, blank=True)

    class Meta:
        db_table = "dwh_dim_property"
        unique_together = [("property_type", "rooms_group", "floor_group", "condition", "material",
                            "builder", "complex_name")]


class DimSource(models.Model):
    code = models.CharField(max_length=10, unique=True)
    name = models.CharField(max_length=40)

    class Meta:
        db_table = "dwh_dim_source"


class DimMaterial(models.Model):
    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=60)
    unit = models.CharField(max_length=20)

    class Meta:
        db_table = "dwh_dim_material"


class DimBuilder(models.Model):
    name = models.CharField(max_length=120, unique=True)

    class Meta:
        db_table = "dwh_dim_builder"


class FactListingSnapshot(models.Model):
    """Объявление за день. Изменение цены не перезаписывает строку: на каждый день пишется снимок."""

    listing_id = models.BigIntegerField(db_index=True)  # Property.id
    date = models.ForeignKey(DimDate, db_column="date_key", on_delete=models.CASCADE)
    location = models.ForeignKey(DimLocation, on_delete=models.PROTECT)
    property = models.ForeignKey(DimProperty, on_delete=models.PROTECT)
    source = models.ForeignKey(DimSource, on_delete=models.PROTECT)
    deal_type = models.CharField(max_length=4)
    price_usd = models.FloatField()
    area = models.FloatField()
    price_per_m2 = models.FloatField()
    is_active = models.BooleanField(default=True)
    days_on_market = models.IntegerField(default=0)
    # Попадает ли строка в расчёты: без дубликатов, выбросов и подозрительных координат.
    is_clean = models.BooleanField(default=True, db_index=True)
    est_diff_pct = models.FloatField(null=True, blank=True)

    class Meta:
        db_table = "dwh_fact_listing_snapshot"
        unique_together = [("listing_id", "date")]
        indexes = [models.Index(fields=["date", "deal_type", "is_clean"])]


class _AreaPrice(models.Model):
    deal_type = models.CharField(max_length=4)
    property_type = models.CharField(max_length=12)  # all — все типы
    rooms_group = models.CharField(max_length=4)  # all, 1, 2, 3, 4+, -
    count = models.IntegerField()
    median_ppm2 = models.FloatField()
    p25 = models.FloatField()
    p75 = models.FloatField()
    mean_ppm2 = models.FloatField()
    median_area = models.FloatField(null=True)
    median_price = models.FloatField(null=True)

    class Meta:
        abstract = True


class FactHexPriceDaily(_AreaPrice):
    hex_id = models.CharField(max_length=20, db_index=True)
    resolution = models.PositiveSmallIntegerField()
    date = models.ForeignKey(DimDate, db_column="date_key", on_delete=models.CASCADE)

    class Meta:
        db_table = "dwh_fact_hex_price_daily"
        unique_together = [("hex_id", "resolution", "date", "deal_type", "property_type", "rooms_group")]


class FactDistrictPriceDaily(_AreaPrice):
    """Район за день. Строка с district='Бишкек' — весь город."""

    district = models.CharField(max_length=80, db_index=True)
    date = models.ForeignKey(DimDate, db_column="date_key", on_delete=models.CASCADE)
    bargain_share = models.FloatField(null=True)  # доля выгодных: цена ниже оценки модели на 8% и более

    class Meta:
        db_table = "dwh_fact_district_price_daily"
        unique_together = [("district", "date", "deal_type", "property_type", "rooms_group")]


class FactMonthlyPrice(models.Model):
    """Месячный ряд для индекса и прогноза.

    basis='snapshot' — по собственным снимкам. basis='published' — восстановлено по датам публикации
    ещё активных объявлений: это предварительный ряд со смещением выживших, он так и подписывается.
    """

    scope = models.CharField(max_length=10)  # city, district, hex
    key = models.CharField(max_length=80)  # Бишкек, название района или hex_id
    deal_type = models.CharField(max_length=4)
    property_type = models.CharField(max_length=12)
    month = models.DateField()  # первое число месяца
    count = models.IntegerField()
    median_ppm2 = models.FloatField()
    p25 = models.FloatField()
    p75 = models.FloatField()
    basis = models.CharField(max_length=10)

    class Meta:
        db_table = "dwh_fact_monthly_price"
        unique_together = [("scope", "key", "deal_type", "property_type", "month", "basis")]


class FactMaterialPrice(models.Model):
    date = models.ForeignKey(DimDate, db_column="date_key", on_delete=models.CASCADE)
    material = models.ForeignKey(DimMaterial, on_delete=models.PROTECT)
    price_kgs = models.FloatField()
    unit = models.CharField(max_length=20)
    source = models.CharField(max_length=60, blank=True)

    class Meta:
        db_table = "dwh_fact_material_price"
        unique_together = [("date", "material")]


class FactMacro(models.Model):
    date = models.OneToOneField(DimDate, db_column="date_key", on_delete=models.CASCADE, primary_key=True)
    usd_kgs = models.FloatField(null=True)
    policy_rate = models.FloatField(null=True)
    mortgage_rate = models.FloatField(null=True)
    source = models.CharField(max_length=60, blank=True)  # demo — вымышленный ряд демо-режима

    class Meta:
        db_table = "dwh_fact_macro"


class FactForecast(models.Model):
    scope = models.CharField(max_length=10)  # city, district, hex
    key = models.CharField(max_length=80)  # Бишкек, название района или hex_id
    deal_type = models.CharField(max_length=4)
    target_month = models.DateField()
    horizon = models.PositiveSmallIntegerField()  # 1, 3, 6
    ppm2_pred = models.FloatField()
    ppm2_low = models.FloatField()
    ppm2_high = models.FloatField()
    model_version = models.CharField(max_length=40)
    algorithm = models.CharField(max_length=30)
    # beats_naive / naive_only / preliminary / by_district — метка качества на странице прогноза
    quality = models.CharField(max_length=20)
    created_on = models.DateField()

    class Meta:
        db_table = "dwh_fact_forecast"
        unique_together = [("scope", "key", "deal_type", "target_month", "horizon")]


class FactChatEvent(models.Model):
    session_id = models.CharField(max_length=40, db_index=True)
    date = models.DateField(db_index=True)
    intent = models.CharField(max_length=30)
    slots = models.JSONField(default=dict)
    shown_ids = models.JSONField(default=list)
    clicked_id = models.BigIntegerField(null=True, blank=True)
    understood = models.BooleanField(default=True)
    text = models.CharField(max_length=300, blank=True)

    class Meta:
        db_table = "dwh_fact_chat_event"


class QualityDaily(models.Model):
    """Метрики качества за день (раздел 9 ТЗ) для дашборда и API."""

    date = models.DateField("Дата", unique=True)
    metrics = models.JSONField("Метрики", default=dict)

    class Meta:
        db_table = "dwh_quality_daily"
        verbose_name = "Метрики качества за день"
        verbose_name_plural = "Метрики качества"


class PipelineRun(models.Model):
    """Журнал запусков потоков. Страница статуса читает его, даже когда Airflow не поднят."""

    STATUSES = [("running", "Выполняется"), ("success", "Успех"), ("failed", "Сбой"), ("suspicious", "Подозрительно")]

    dag = models.CharField("Поток", max_length=40, db_index=True)
    task = models.CharField("Шаг", max_length=40, db_index=True)
    run_date = models.DateField("Дата данных", db_index=True)
    source = models.CharField("Источник", max_length=10, blank=True)
    status = models.CharField("Статус", max_length=12, choices=STATUSES, default="running")
    rows = models.IntegerField("Строк", default=0)
    message = models.TextField("Сообщение", blank=True)
    started_at = models.DateTimeField("Начало", auto_now_add=True)
    finished_at = models.DateTimeField("Конец", null=True, blank=True)

    class Meta:
        db_table = "dwh_pipeline_run"
        ordering = ["-started_at"]
        verbose_name = "Запуск потока"
        verbose_name_plural = "Журнал запусков"
