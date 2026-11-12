import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

# Необязательный файл .env рядом с manage.py: например DATABASE_URL=postgres://user:password@localhost:5432/geodom
_env_file = BASE_DIR / ".env"
if _env_file.exists():
    for _line in _env_file.read_text(encoding="utf-8").splitlines():
        if "=" in _line and not _line.lstrip().startswith("#"):
            _key, _value = _line.split("=", 1)
            os.environ.setdefault(_key.strip(), _value.strip().strip("\"'"))

# База, озеро, модели и плитки карты живут вне папки кода: здесь их тысячи файлов, а папка лежит в OneDrive.
DATA_DIR = Path(os.environ.get("GEODOM_DATA", Path.home() / "geodom-data"))


def _flag(name, default):
    return os.environ.get(name, "1" if default else "0").lower() in ("1", "true", "yes", "on")


DEV_SECRET = "dev-only-not-for-production"
SECRET_KEY = os.environ.get("SECRET_KEY", DEV_SECRET)
DEBUG = _flag("DEBUG", True)
if not DEBUG and SECRET_KEY == DEV_SECRET:
    raise ImproperlyConfigured("При DEBUG=0 задайте SECRET_KEY в переменных окружения")
# .ngrok-free.app — адрес туннеля для камеры телефона: браузер даёт доступ к камере только по https.
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "127.0.0.1,localhost,testserver,.ngrok-free.app").split(",")
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "https://*.ngrok-free.app").split(",") if o]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "realty",
    "warehouse",
    "pricing",
    "assistant",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {
        "builtins": ["realty.templatetags.geodom"],
        "context_processors": [
            "django.template.context_processors.request",
            "django.contrib.auth.context_processors.auth",
            "django.contrib.messages.context_processors.messages",
            "config.context.site",
        ],
    },
}]

_db = os.environ.get("DATABASE_URL")
if _db:
    u = urlparse(_db)
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": u.path.lstrip("/"), "USER": u.username, "PASSWORD": u.password,
        "HOST": u.hostname, "PORT": u.port or 5432,
        "OPTIONS": {"options": "-c search_path=public,dwh"},
    }}
else:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("GEODOM_DB", DATA_DIR / "db.sqlite3"),
        "OPTIONS": {"timeout": 30},
    }}

_redis = os.environ.get("REDIS_URL")
CACHES = {"default": (
    {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": _redis} if _redis
    else {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "geodom"}
)}

LANGUAGE_CODE = "ru"
TIME_ZONE = "Asia/Bishkek"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "my_listings"
LOGOUT_REDIRECT_URL = "map"

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser", "rest_framework.parsers.FormParser"],
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.AnonRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {"anon": "60/min", "chat": "20/min"},
    "EXCEPTION_HANDLER": "config.api.exception_handler",
}

# --- город и геослой (раздел 8 ТЗ)
CITY_NAME = "Бишкек"
CITY_CENTER = (42.8766, 74.6038)  # площадь Ала-Тоо
BBOX = (42.78, 42.95, 74.45, 74.75)  # юг, север, запад, восток
HEX_RESOLUTIONS = (7, 8, 9)
GEO_MAX_DISCREPANCY_M = int(os.environ.get("GEO_MAX_DISCREPANCY_M", 150))
# Решение владельца от 06.11.2026 (раздел 8 ТЗ допускает ослабление правила): объявление, где указана только улица,
# принимается с точностью «улица», если точка продавца лежит у этой улицы. Центр улицы точкой не становится.
ACCEPT_STREET_LEVEL = _flag("ACCEPT_STREET_LEVEL", True)
GEO_STREET_MAX_DISTANCE_M = int(os.environ.get("GEO_STREET_MAX_DISTANCE_M", 200))
GEO_SUSPECT_MIN_COUNT = 4
GEO_SUSPECT_MIN_ADDRESSES = 3
# Точки-заглушки: сайты подставляют их, когда продавец не указал место. Это не координаты дома.
GEO_PLACEHOLDERS = [(42.8746212, 74.5697617), (42.8746, 74.5698), (42.87, 74.59), (42.8766, 74.6038)]

# --- сбор данных (раздел 5 ТЗ)
# Соглашения house.kg (п. 12.3, 14.1) и lalafo.kg (п. 2.21, 2.22.2) запрещают автоматический сбор без
# письменного разрешения. Поэтому по умолчанию сбор выключен: источник включается только этой настройкой,
# например GEODOM_SOURCES=house,lalafo, когда разрешение получено.
ENABLED_SOURCES = [s for s in os.environ.get("GEODOM_SOURCES", "").split(",") if s]
SCRAPE_DELAY_SEC = float(os.environ.get("SCRAPE_DELAY_SEC", 2.0))
PROJECT_UA = os.environ.get("GEODOM_USER_AGENT", "GeoDom/1.0 (student real-estate analytics project)")
PHONE_HASH_SALT = os.environ.get("PHONE_HASH_SALT", "geodom-phone-salt")
INGEST_MIN_RATIO = 0.5  # меньше 50% от вчерашнего объёма — поток останавливается

# --- подложка карты: браузер ходит только на наш сервер, поэтому блокаторы и CDN не мешают
TILE_UPSTREAM = os.environ.get("TILE_UPSTREAM", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
TILE_DIR = DATA_DIR / "tiles"
TILE_MAX_AGE_DAYS = 30

# --- озеро, модели, журнал экспериментов
LAKE_ROOT = os.environ.get("LAKE_ROOT", str(DATA_DIR / "lake"))
MODELS_DIR = DATA_DIR / "models"
MLFLOW_TRACKING_URI = os.environ.get("MLFLOW_TRACKING_URI", (DATA_DIR / "mlruns").as_uri())
ETL_ENGINE = os.environ.get("ETL_ENGINE", "pandas")  # pandas или spark (нужны pip install pyspark и Java)
AIRFLOW_API_URL = os.environ.get("AIRFLOW_API_URL", "")

# Готовые страницы для гостей кэшируются: нагрузка 50 пользователей укладывается в норму ТЗ. Тесты кэш не используют.
PAGE_CACHE_SECONDS = int(os.environ.get("PAGE_CACHE_SECONDS", 0 if "test" in sys.argv else 300))

# --- фото пользователей и ИИ-помощник
MEDIA_ROOT = DATA_DIR / "media"
MEDIA_URL = "/media/"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b")
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", 120))
RENOVATION_CNN = DATA_DIR / "models" / "renovation_cnn.pt"
# Проверка «на фото жильё?» перед сетью ремонта; пустое значение выключает её
CLIP_MODEL = os.environ.get("CLIP_MODEL", "openai/clip-vit-base-patch32")
# Датасеты и тяжёлые веса (гигабайты) держим отдельно от базы: GEODOM_AI_DIR в .env, например D:\geodom-ai
AI_DIR = Path(os.environ.get("GEODOM_AI_DIR", DATA_DIR / "ai"))
CNN_DATASET = AI_DIR / "datasets" / "cnn_dataset"
# Генерация картинок нужна видеокарта от 8 ГБ: без флага модуль выключен, сайт объясняет почему.
HEAVY_AI = _flag("GEODOM_HEAVY_AI", False)
SD_MODEL = os.environ.get("SD_MODEL", "stable-diffusion-v1-5/stable-diffusion-v1-5")
SD_CONTROLNET = os.environ.get("SD_CONTROLNET", "lllyasviel/sd-controlnet-canny")
