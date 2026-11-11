from datetime import date

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from realty import geo
from realty.cleaning import noon, review_key, take_off_map
from realty.models import Property, RejectedListing, ReviewItem
from warehouse.runlog import track

MAX_SERVICE_FAILURES = 3


class Command(BaseCommand):
    help = "Сверить точки ещё не проверенных объявлений с домом по Nominatim. Демо-данные не трогает"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=300)
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        day = options["date"] or timezone.localdate()
        stamp = noon(day)
        checked = mismatched = failures = 0
        with track("clean_listings", "geocheck", day) as run:
            queue = (Property.objects.exclude(source="demo")
                     .filter(is_active=True, geo_checked_at__isnull=True, lat__isnull=False, geo_source="card")
                     .order_by("-first_seen_at")[:options["limit"]])
            for prop in queue:
                answer = geo.geocode(prop.street, prop.house_number, prop.district)
                if answer is None:  # сервис не ответил: объявление останется непроверенным до следующего запуска
                    failures += 1
                    if failures >= MAX_SERVICE_FAILURES:
                        break
                    continue
                failures = 0
                checked += 1
                prop.geo_checked_at = stamp
                if answer["found"] and answer["precision"] == "exact":
                    prop.geo_distance_m = round(geo.distance_m(prop.lat, prop.lng, answer["lat"], answer["lng"]), 1)
                    if prop.geo_distance_m > settings.GEO_MAX_DISCREPANCY_M:
                        mismatched += 1
                        self._to_review(prop, answer, day)
                        take_off_map(prop, prop.geo_distance_m)
                prop.save()
            run.rows = checked
            run.message = f"Проверено {checked}, снято с карты {mismatched}"
            if failures >= MAX_SERVICE_FAILURES:
                run.message += ", остановлено: геокодер не отвечает"
        self.stdout.write(run.message)

    def _to_review(self, prop, answer, day):
        detail = (f"Точка карточки в {prop.geo_distance_m:.0f} м от дома по геокодеру "
                  f"(порог {settings.GEO_MAX_DISCREPANCY_M} м)")
        ReviewItem.objects.get_or_create(
            key=review_key(prop.source, prop.external_id),
            defaults={"kind": "address", "property": prop,
                      "payload": {"source": prop.source, "external_id": prop.external_id, "url": prop.url,
                                  "address_raw": prop.address_raw, "address": prop.address, "card_lat": prop.lat,
                                  "card_lng": prop.lng, "geo_lat": answer["lat"], "geo_lng": answer["lng"],
                                  "distance_m": prop.geo_distance_m, "detail": detail}})
        RejectedListing.objects.update_or_create(
            source=prop.source, external_id=prop.external_id, seen_on=day,
            defaults={"url": prop.url, "reason": "geo_mismatch", "detail": detail[:300],
                      "address_raw": prop.address_raw, "lat": prop.lat, "lng": prop.lng})
