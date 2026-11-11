"""Общий формат объявления и всё, что нужно любому источнику: загрузчик, очистка персональных данных."""
import hashlib
import re
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

import requests
from django.conf import settings

SITES = {"house.kg": "house", "lalafo.kg": "lalafo"}
RETRY_PAUSES_SEC = (5, 20)  # раздел 7 ТЗ: три попытки с нарастающей паузой


@dataclass
class RawListing:
    """Объявление как его понял парсер. Решение о приёме принимает только realty.validator."""

    source: str
    external_id: str
    url: str = ""
    title: str = ""
    description: str = ""
    deal_type: str = ""
    property_type: str = ""
    price: Optional[float] = None
    currency: str = ""
    area: Optional[float] = None
    rooms: Optional[int] = None
    floor: Optional[int] = None
    floors_total: Optional[int] = None
    condition: str = "unknown"
    material: str = "unknown"
    series: str = ""
    complex_name: str = ""
    builder: str = ""
    year_built: Optional[int] = None
    district_raw: str = ""
    address_raw: str = ""
    house_number_raw: str = ""
    lat: Optional[float] = None
    lng: Optional[float] = None
    phone_hash: str = ""
    published_at: str = ""  # ISO 8601
    daily_rent: bool = False  # посуточная цена не сравнима с арендой в месяц


def parse_plain(payload):
    """Запись демо-режима: поля RawListing как есть."""
    return RawListing(**payload)


class Fetcher:
    """Загрузчик с паузой и честным заголовком. Сайт с соглашением, запрещающим сбор, откроет только разрешение."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = settings.PROJECT_UA
        self._last = 0.0

    def _pause(self):
        wait = settings.SCRAPE_DELAY_SEC - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def get(self, url, **kwargs):
        host = urlparse(url).hostname or ""
        source = next((s for site, s in SITES.items() if host == site or host.endswith("." + site)), None)
        if source and source not in settings.ENABLED_SOURCES:
            raise PermissionError(f"Источник {source} не разрешён настройкой GEODOM_SOURCES, запрос не отправлен")
        for attempt in range(len(RETRY_PAUSES_SEC) + 1):
            self._pause()
            try:
                response = self.session.get(url, timeout=30, **kwargs)
                response.raise_for_status()
                return response
            except requests.RequestException:
                if attempt == len(RETRY_PAUSES_SEC):
                    raise
                time.sleep(RETRY_PAUSES_SEC[attempt])


def phone_hash(phone):
    """Хэш номера. Последние 9 цифр: +996 555 12-34-56 и 0555 123456 должны совпасть на разных площадках."""
    digits = re.sub(r"\D", "", str(phone or ""))[-9:]
    return hashlib.sha256((settings.PHONE_HASH_SALT + digits).encode()).hexdigest() if digits else ""


_DROP_KEYS = {"images", "image", "photos", "photo", "avatar", "logo", "video_url", "video_thumbnail", "banner",
              "mortgage_data", "credit", "installment", "company_name", "username", "name_seller",
              "dealer_name", "dealer_slug", "dealer_image", "dealer_address", "dealer_whatsapp", "cadastre_number"}
# Продавцы пишут номер и так: 0555/123/456, +996//555\\12\\34\\56.
_PHONE_IN_TEXT = re.compile(
    r"(?<!\d)(?:(?:\+?\s*996|0)[\s\-()/\\]*\d{3}|[2-9]\d{2})[\s\-()/\\]*\d{2,3}[\s\-()/\\]*\d{2}[\s\-()/\\]*\d{0,2}(?!\d)")


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items()
                if k not in _DROP_KEYS and "user" not in k and "phone" not in k and k != "mobile"}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def scrub(payload):
    """Подготовить запись к bronze. ТЗ требует хранить сырой ответ без изменений и телефоны только хэшем;
    приоритет у персональных данных, поэтому телефоны, имена, аватары и фото в bronze не попадают."""
    phones = payload.get("phones") or payload.get("all_phones") or payload.get("mobile") or payload.get("phone")
    first = phones[0] if isinstance(phones, list) and phones else phones
    clean = _strip(payload)
    clean["phone_hash"] = phone_hash(first) if first else ""
    for key in ("description", "title"):
        if isinstance(clean.get(key), str):
            clean[key] = _PHONE_IN_TEXT.sub("[телефон]", clean[key])
    return clean
