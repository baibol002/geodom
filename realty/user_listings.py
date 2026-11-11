"""Объявления пользователей. Путь тот же, что у остальных источников: bronze, единый валидатор, Property."""
from django import forms
from django.utils import timezone

from warehouse import lake

from . import cleaning, jobs, staff, validator
from .models import ListingPhoto, Property, RejectedListing, ReviewItem
from .scrapers.base import parse_plain

PRICE_WARN_PCT = 25  # дальше этого от оценки модели цена считается заметно выше или ниже рынка


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleImageField(forms.ImageField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput(attrs={"accept": "image/*"}))
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single = super().clean
        if isinstance(data, (list, tuple)):
            return [single(d, initial) for d in data if d]
        return [single(data, initial)] if data else []


class UserListingForm(staff.ListingForm):
    url = None
    published = None
    photos = MultipleImageField(label="Фото квартиры", required=False)
    confirm_price = forms.BooleanField(label="Цена заметно отличается от рынка, всё равно сохранить", required=False)


def initial_from(prop):
    return {"deal": prop.deal_type, "ptype": prop.property_type, "street": prop.street, "house": prop.house_number,
            "price": prop.price_original or prop.price_usd, "currency": prop.currency, "area": prop.area, "rooms": prop.rooms,
            "floor": prop.floor, "floors_total": prop.floors_total, "condition": prop.condition, "material": prop.material,
            "year_built": prop.year_built, "district": prop.district, "complex_name": prop.complex_name,
            "description": prop.description, "lat": prop.lat, "lng": prop.lng}


def recommend(data):
    """Рекомендуемая цена от аналитика цен. None, если точки на карте нет или модель ещё не обучена."""
    from pricing.service import ValuationError, predict_price
    if data.get("lat") is None or data.get("lng") is None:
        return None
    try:
        return predict_price(data["area"], data["lat"], data["lng"], deal=data["deal"], ptype=data["ptype"],
                             rooms=data.get("rooms"), floor=data.get("floor"), floors_total=data.get("floors_total"),
                             condition=data.get("condition") or "unknown", material=data.get("material") or "unknown",
                             price=data.get("price"), currency=data.get("currency") or "USD")
    except ValuationError:
        return None


def far_from_market(advice):
    return advice is not None and advice["diff_pct"] is not None and abs(advice["diff_pct"]) >= PRICE_WARN_PCT


def analyze_photos(prop):
    """Состояние ремонта по фото. Вернуть итог или None, если нейросеть не подключена."""
    from assistant import vision
    results = []
    for photo in prop.photos.filter(condition=""):
        try:
            r = vision.classify(photo.image.path)
        except vision.Unavailable:
            return None
        photo.condition, photo.confidence = r["code"], r["confidence"]
        photo.save(update_fields=["condition", "confidence"])
    for photo in prop.photos.exclude(condition=""):
        results.append({"code": photo.condition, "confidence": photo.confidence or 0})
    return vision.majority(results)


def save(user, data, photos, prop=None):
    """Создать или обновить объявление. Вернуть (объявление или None, причина отказа, итог по фото)."""
    payload = staff.payload_from({**data, "external_id": prop.external_id if prop else None}, source="user")
    day = timezone.localdate()
    decision = validator.validate(parse_plain(payload), day=day, network=True)
    if decision.status == "rejected":
        return None, decision.detail, None
    staff._to_bronze([payload], day, source="user")
    cleaning.clean_day(day, sources=["user"], only={payload["external_id"]})
    listing = Property.objects.filter(source="user", external_id=payload["external_id"]).first()
    if listing is None:
        return None, "Объявление не принято проверкой адреса.", None
    if listing.owner_id is None:
        listing.owner = user
        listing.save(update_fields=["owner"])
    for image in photos:
        ListingPhoto.objects.create(property=listing, image=image)
    verdict = analyze_photos(listing)
    if verdict and listing.condition == "unknown":
        listing.condition = verdict["code"]
        listing.save(update_fields=["condition"])
    jobs.refresh()
    return listing, "", verdict


def delete(prop):
    """Удалить объявление пользователя вместе с сырой записью: повторная очистка его не вернёт."""
    for day in lake.bronze_days("user"):
        records = lake.read_bronze("user", day)
        kept = [r for r in records if str(r["external_id"]) != prop.external_id]
        if len(kept) != len(records):
            lake.write_bronze("user", day, kept)
    RejectedListing.objects.filter(source="user", external_id=prop.external_id).delete()
    ReviewItem.objects.filter(key__endswith=f"user:{prop.external_id}").delete()
    for photo in prop.photos.all():
        photo.image.delete(save=False)
    prop.delete()
    jobs.refresh()
