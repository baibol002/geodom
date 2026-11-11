from django.db import models


class ModelVersion(models.Model):
    """Версия модели: страница «Модели» читает эту таблицу, подробности эксперимента лежат в MLflow."""

    KINDS = [("valuation", "A. Оценка объекта"), ("forecast", "B. Прогноз по локации"), ("chat", "C. Разбор запросов чата")]
    STATUSES = [("active", "Рабочая"), ("candidate", "Кандидат"), ("rejected", "Отклонена")]

    kind = models.CharField(max_length=10, choices=KINDS, db_index=True)
    deal_type = models.CharField(max_length=4, blank=True)  # sale, rent; для чата пусто
    version = models.CharField(max_length=40, unique=True)
    algorithm = models.CharField(max_length=40)
    status = models.CharField(max_length=10, choices=STATUSES, default="candidate", db_index=True)
    metrics = models.JSONField(default=dict)  # метрики всех сравниваемых алгоритмов на отложенных данных
    params = models.JSONField(default=dict)
    importances = models.JSONField(default=list)  # [[признак, важность], ...]
    data_version = models.CharField(max_length=40, blank=True)  # дата и число строк обучающей выборки
    artifact = models.CharField(max_length=300, blank=True)  # путь к файлу модели
    mlflow_run_id = models.CharField(max_length=40, blank=True)
    notes = models.TextField(blank=True)
    trained_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-trained_at"]


class BuildPrice(models.Model):
    """Цена для расчёта стройки: из открытого источника с датой или от администратора. Пусто — цена не задана."""

    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=120)
    unit = models.CharField(max_length=20)
    low = models.FloatField(null=True, blank=True, help_text="сом за единицу; нижняя граница найденных цен")
    high = models.FloatField(null=True, blank=True, help_text="сом за единицу; верхняя граница")
    source = models.CharField(max_length=200, blank=True)
    url = models.URLField(max_length=300, blank=True)
    as_of = models.CharField(max_length=30, blank=True, help_text="когда цена была актуальна")

    class Meta:
        ordering = ["id"]
        verbose_name = "Цена для расчёта стройки"
        verbose_name_plural = "Цены для расчёта стройки"

    def __str__(self):
        return self.name
