import io
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from realty.models import Property
from realty.tests import POINT, NoNetworkCase
from warehouse import lake


def png():
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 180, 160)).save(buffer, "PNG")
    return SimpleUploadedFile("room.png", buffer.getvalue(), content_type="image/png")


class UserListingTests(NoNetworkCase):
    FORM = {"deal": "sale", "ptype": "apartment", "street": "Киевская", "house": "95", "price": "85000", "currency": "USD",
            "area": "64", "rooms": "2", "floor": "5", "floors_total": "9", "condition": "good", "material": "brick",
            "lat": str(POINT[0]), "lng": str(POINT[1]), "action": "save"}

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user("seller", password="x")
        self.client.force_login(self.owner)
        for target in ("realty.jobs._spawn", "realty.user_listings.recommend"):
            patcher = mock.patch(target, side_effect=(lambda fn: None) if target.endswith("_spawn") else (lambda data: None))
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, **changes):
        return self.client.post(reverse("listing_add"), {**self.FORM, **changes})

    def test_signup_logs_in_and_opens_my_listings(self):
        self.client.logout()
        response = self.client.post(reverse("signup"), {"username": "newbie", "password1": "Strong-pass-123",
                                                        "password2": "Strong-pass-123"})
        self.assertRedirects(response, reverse("my_listings"))
        self.assertEqual(int(self.client.session["_auth_user_id"]), User.objects.get(username="newbie").pk)

    def test_pages_need_login(self):
        self.client.logout()
        for name in ("my_listings", "listing_add"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 302)
        self.assertEqual(self.client.get(reverse("signup")).status_code, 200)

    def test_owner_adds_listing_that_passes_validator(self):
        response = self.add()
        prop = Property.objects.get(source="user")
        self.assertRedirects(response, reverse("listing", args=[prop.pk]))
        self.assertEqual((prop.owner, prop.geo_precision, prop.is_active), (self.owner, "exact", True))
        self.assertEqual(len(lake.read_bronze("user", timezone.localdate())), 1)
        self.assertContains(self.client.get(reverse("listing", args=[prop.pk])), "Изменить моё объявление")
        self.assertContains(self.client.get(reverse("my_listings")), "Киевская 95")

    def test_listing_without_house_is_refused(self):
        response = self.add(street="рядом с Вефой", house="нет")
        self.assertContains(response, "не принято")
        self.assertFalse(Property.objects.filter(source="user").exists())

    def test_only_owner_edits_and_deletes(self):
        self.add()
        prop = Property.objects.get(source="user")
        stranger = User.objects.create_user("other", password="x")
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(reverse("listing_edit", args=[prop.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("listing_delete", args=[prop.pk])).status_code, 404)
        self.client.force_login(self.owner)
        self.client.post(reverse("listing_edit", args=[prop.pk]), {**self.FORM, "price": "90000"})
        prop.refresh_from_db()
        self.assertEqual(prop.price_usd, 90000)
        self.assertEqual(Property.objects.filter(source="user").count(), 1)
        self.client.post(reverse("listing_delete", args=[prop.pk]))
        self.assertFalse(Property.objects.filter(source="user").exists())
        self.assertEqual(lake.read_bronze("user", timezone.localdate()), [])

    def test_price_far_from_market_needs_confirmation(self):
        advice = {"total": 60000, "low": 52000, "high": 68000, "ppm2": 937, "diff_pct": 41.6}
        with mock.patch("realty.user_listings.recommend", return_value=advice):
            response = self.add()
            self.assertContains(response, "выше рынка на 42%")
            self.assertFalse(Property.objects.filter(source="user").exists())
            self.add(confirm_price="on")
        self.assertTrue(Property.objects.filter(source="user").exists())

    def test_photo_fills_unknown_condition(self):
        verdict = {"code": "euro", "label": "евроремонт", "confidence": 0.9, "probs": {}}
        with mock.patch("assistant.vision.classify", return_value=verdict):
            self.add(condition="unknown", photos=png())
        prop = Property.objects.get(source="user")
        self.assertEqual(prop.condition, "euro")
        self.assertEqual(prop.photos.get().condition, "euro")
