from django.conf import settings
from django.db import models


class Property(models.Model):
    """Объявление. Сюда попадает только то, что прошло единый валидатор (раздел 8 ТЗ)."""

    SOURCES = [("house", "house.kg"), ("lalafo", "lalafo.kg"), ("manual", "внесено вручную"), ("user", "пользователь"), ("demo", "демо-данные")]
    DEALS = [("sale", "Продажа"), ("rent", "Аренда")]
    TYPES = [("apartment", "Квартира"), ("house", "Дом"), ("commercial", "Коммерция")]
    CONDITIONS = [("euro", "Евроремонт"), ("good", "Хороший"), ("average", "Средний"),
                  ("pso", "Под самоотделку"), ("unfinished", "Не достроено"), ("unknown", "Не указан")]
    MATERIALS = [("brick", "Кирпич"), ("panel", "Панель"), ("monolith", "Монолит"),
                 ("block", "Блок"), ("other", "Другое"), ("unknown", "Не указан")]
    PRECISION = [("exact", "Точный адрес дома"), ("street", "Только улица"),
                 ("district", "Только район"), ("none", "Нет адреса")]

    source = models.CharField(max_length=10, choices=SOURCES)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="listings")  # пусто у собранных с сайтов
    external_id = models.CharField(max_length=64)
    url = models.URLField(max_length=500, blank=True)
    title = models.CharField(max_length=300, blank=True)
    description = models.TextField(blank=True)

    deal_type = models.CharField(max_length=4, choices=DEALS, db_index=True)
    property_type = models.CharField(max_length=12, choices=TYPES, default="apartment", db_index=True)
    condition = models.CharField(max_length=10, choices=CONDITIONS, default="unknown")
    material = models.CharField(max_length=10, choices=MATERIALS, default="unknown")
    series = models.CharField(max_length=60, blank=True)
    complex_name = models.CharField(max_length=120, blank=True)
    builder = models.CharField(max_length=120, blank=True)
    year_built = models.PositiveSmallIntegerField(null=True, blank=True)

    price_usd = models.FloatField()
    price_original = models.FloatField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="USD")
    area = models.FloatField()
    price_per_m2 = models.FloatField(db_index=True)
    rooms = models.PositiveSmallIntegerField(null=True, blank=True)
    floor = models.SmallIntegerField(null=True, blank=True)
    floors_total = models.PositiveSmallIntegerField(null=True, blank=True)
    price_drops = models.PositiveSmallIntegerField(default=0)

    city = models.CharField(max_length=60, default="Бишкек", db_index=True)
    district_raw = models.CharField(max_length=200, blank=True)
    district = models.CharField(max_length=80, blank=True, db_index=True)
    district_approx = models.BooleanField(default=False)  # район определён по соседним объявлениям, а не из текста
    address_raw = models.CharField(max_length=300, blank=True)
    street = models.CharField(max_length=160, blank=True)
    house_number = models.CharField(max_length=30, blank=True)
    address = models.CharField(max_length=300, blank=True)

    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    geo_precision = models.CharField(max_length=10, choices=PRECISION, default="none", db_index=True)
    geo_source = models.CharField(max_length=20, blank=True)  # card / nominatim / manual
    geo_suspect = models.BooleanField(default=False, db_index=True)
    geo_distance_m = models.FloatField(null=True, blank=True)  # расхождение точки и дома по геокодеру
    geo_checked_at = models.DateTimeField(null=True, blank=True)

    hex_r7 = models.CharField(max_length=20, blank=True, db_index=True)
    hex_r8 = models.CharField(max_length=20, blank=True, db_index=True)
    hex_r9 = models.CharField(max_length=20, blank=True, db_index=True)

    phone_hash = models.CharField(max_length=64, blank=True, db_index=True)  # телефон хранится только хэшем
    fingerprint = models.CharField(max_length=40, blank=True, db_index=True)
    duplicate_of = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="duplicates")
    is_outlier = models.BooleanField(default=False, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    # Оценка модели A кладётся сюда при пересчёте: так список и дашборды не вызывают модель на каждый запрос.
    est_ppm2 = models.FloatField(null=True, blank=True)
    est_low = models.FloatField(null=True, blank=True)
    est_high = models.FloatField(null=True, blank=True)
    est_diff_pct = models.FloatField(null=True, blank=True, db_index=True)  # цена против оценки, %
    est_version = models.CharField(max_length=40, blank=True)

    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("source", "external_id")]
        verbose_name = "Объявление"
        verbose_name_plural = "Объявления"

    def __str__(self):
        return self.title or f"{self.source}:{self.external_id}"


class RejectedListing(models.Model):
    """Журнал пропусков: почему объявление не попало в Property и silver."""

    REASONS = [
        ("no_address", "Нет адреса"),
        ("no_house_number", "Нет номера дома"),
        ("unparsed_address", "Адрес не распознан"),
        ("outside_city", "Вне города"),
        ("geo_mismatch", "Расхождение адреса и точки"),
        ("placeholder_coords", "Координаты-заглушка"),
        ("no_price_area", "Нет цены или площади"),
        ("area_range", "Площадь вне диапазона"),
        ("ppm2_range", "Цена за м² вне диапазона"),
        ("bad_currency", "Неизвестная валюта"),
        ("bad_record", "Запись не разобрана"),
    ]

    source = models.CharField(max_length=10)
    external_id = models.CharField(max_length=64)
    url = models.URLField(max_length=500, blank=True)
    reason = models.CharField(max_length=20, choices=REASONS, db_index=True)
    detail = models.CharField(max_length=300, blank=True)
    address_raw = models.CharField(max_length=300, blank=True)
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    seen_on = models.DateField(db_index=True)

    class Meta:
        unique_together = [("source", "external_id", "seen_on")]
        verbose_name = "Пропущенное объявление"
        verbose_name_plural = "Журнал пропусков"


class ListingPhoto(models.Model):
    """Фото объявления пользователя. Состояние ремонта по фото определяет своя нейросеть, если она подключена."""

    property = models.ForeignKey(Property, on_delete=models.CASCADE, related_name="photos")
    image = models.ImageField(upload_to="photos/%Y/%m/")
    condition = models.CharField(max_length=10, blank=True)
    confidence = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Фото объявления"
        verbose_name_plural = "Фото объявлений"


class ListingFix(models.Model):
    """Правка администратора к пропущенному объявлению: адрес и, если указана, точка. Запись всё равно идёт через валидатор."""

    source = models.CharField(max_length=10)
    external_id = models.CharField(max_length=64)
    street = models.CharField(max_length=160)
    house = models.CharField(max_length=30)
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("source", "external_id")]
        verbose_name = "Правка адреса"
        verbose_name_plural = "Правки адресов"


class ReviewItem(models.Model):
    """Очередь ручной проверки: спорные дубликаты, незнакомые районы, сомнительные адреса."""

    KINDS = [("duplicate", "Возможный дубликат"), ("district", "Незнакомый район"), ("address", "Сомнительный адрес")]
    STATUSES = [("open", "Ждёт решения"), ("confirmed", "Подтверждено"), ("rejected", "Отклонено")]

    kind = models.CharField(max_length=10, choices=KINDS, db_index=True)
    status = models.CharField(max_length=10, choices=STATUSES, default="open", db_index=True)
    # Для kind=address объекта в Property ещё нет: данные лежат в payload, пока администратор не решит.
    property = models.ForeignKey(Property, null=True, blank=True, on_delete=models.CASCADE, related_name="reviews")
    other = models.ForeignKey(Property, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    key = models.CharField(max_length=200, unique=True)  # защита от дублей при повторном запуске
    payload = models.JSONField(default=dict, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Задача проверки"
        verbose_name_plural = "Очередь проверки"


class District(models.Model):
    """Справочник районов (dim_district в ТЗ): название, алиасы, приблизительный центр."""

    name = models.CharField(max_length=80, unique=True)
    city = models.CharField(max_length=60, default="Бишкек")
    aliases = models.JSONField(default=list, blank=True)
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Район"
        verbose_name_plural = "Районы"

    def __str__(self):
        return self.name


class Landmark(models.Model):
    """Ориентир помогает разобрать адрес, но сам по себе адресом не считается."""

    name = models.CharField(max_length=80, unique=True)
    aliases = models.JSONField(default=list, blank=True)
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    verified = models.BooleanField(default=False)

    class Meta:
        ordering = ["name"]
        verbose_name = "Ориентир"
        verbose_name_plural = "Ориентиры"

    def __str__(self):
        return self.name


class GeoCache(models.Model):
    query = models.CharField(max_length=400, unique=True)
    found = models.BooleanField(default=False)
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    precision = models.CharField(max_length=10, default="none")
    created_at = models.DateTimeField(auto_now_add=True)


class Favorite(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="favorites")
    property = models.ForeignKey(Property, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("user", "property")]


class SavedSearch(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="searches")
    name = models.CharField(max_length=120)
    query = models.CharField(max_length=500)  # строка GET-параметров фильтра
    created_at = models.DateTimeField(auto_now_add=True)
