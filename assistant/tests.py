import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from pricing.models import ModelVersion
from realty.models import Property
from warehouse.marts import date_key, dim_date
from warehouse.models import FactChatEvent, FactDistrictPriceDaily, FactForecast

from . import corpus, dialog, nlu, scenarios
from .models import ChatMessage, ChatSession

_counter = iter(range(1, 100000))


def prop(**kw):
    n = next(_counter)
    area = kw.setdefault("area", 60.0)
    price = kw.setdefault("price_usd", 90000.0)
    defaults = dict(source="house", external_id=str(n), deal_type="sale", property_type="apartment", rooms=2, floor=3, floors_total=9,
                    price_per_m2=price / area, district="Джал", address=f"Токтогула {n}", geo_precision="exact", lat=42.84, lng=74.57,
                    condition="good", material="brick", published_at=timezone.now() - timedelta(days=2))
    return Property.objects.create(**{**defaults, **kw})


def slots(text, expect=None):
    return nlu.analyze(text, expect).slots


def hard_count(state, offer):
    return dialog.hard_qs(state, skip=tuple(offer["groups"])).count()


class Base(TestCase):
    def setUp(self):
        cache.clear()

    def talk(self, *turns):
        state, reply = dialog.new_state(), None
        for text in turns:
            reply = dialog.respond(state, text)
        return state, reply


class Numbers(Base):
    def test_money(self):
        for text, value in (("до 100 тысяч", 100000), ("100к", 100000), ("сто тысяч", 100000), ("полтора миллиона", 1500000),
                            ("сто двадцать тысяч", 120000), ("1,5 млн", 1500000), ("до ста тысяч", 100000), ("100 000", 100000),
                            ("не дороже 45к", 45000), ("а за 200?", 200), ("пол миллиона", 500000)):
            self.assertEqual(slots(text).get("price_max"), value, text)
        self.assertEqual(slots("400 долларов")["currency"], "usd")
        self.assertEqual(slots("400 долларов")["price_max"], 400)
        self.assertEqual(slots("30 тысяч сом")["currency"], "kgs")
        got = slots("от 50 до 80 тысяч")
        self.assertEqual((got["price_min"], got["price_max"]), (50000, 80000))

    def test_rooms(self):
        for text, value in (("двушка", ["2"]), ("трёшка", ["3"]), ("2-комн.", ["2"]), ("2к", ["2"]), ("однокомнатная", ["1"]), ("студия", ["1"]),
                            ("2 или 3 комнаты", ["2", "3"]), ("двушку или однушку", ["1", "2"]), ("от 3 комнат", ["3+"])):
            self.assertEqual(slots(text).get("rooms"), value, text)
        self.assertNotIn("price_max", slots("2к"))
        self.assertEqual(slots("двушка")["ptype"], "apartment")

    def test_places(self):
        for text, value in (("юг2", ["Юг-2"]), ("на джале", ["Джал"]), ("в центре", ["Центр"]), ("в Асанбае", ["Асанбай"]), ("в 10 мкр", ["10 мкр"]),
                            ("кок-жар", ["Кок-Жар"]), ("в Золотом квадрате", ["Золотой квадрат"]), ("в цетре", ["Центр"])):
            self.assertEqual(slots(text).get("district"), value, text)
        self.assertEqual(slots("возле Вефы")["landmark"], "Вефа")
        self.assertNotIn("district", slots("возле торгового центра"))
        self.assertNotIn("price_max", slots("юг2"))

    def test_floor_deal_material(self):
        self.assertTrue(slots("не первый")["not_first"])
        self.assertTrue(slots("не последний этаж")["not_last"])
        got = slots("не на первом и не на последнем")
        self.assertTrue(got["not_first"] and got["not_last"])
        self.assertEqual(slots("выше третьего этажа")["floor_min"], 4)
        self.assertEqual(slots("не выше 5 этажа")["floor_max"], 5)
        self.assertEqual(slots("этаж низкий")["reason"], "floor_low")
        for text, deal in (("куплю", "sale"), ("покупка", "sale"), ("снять", "rent"), ("аренда", "rent")):
            self.assertEqual(slots(text)["deal"], deal, text)
        self.assertEqual(slots("кирпичный")["material"], ["brick"])
        self.assertEqual(slots("евроремонт")["condition"], ["euro"])
        self.assertEqual(slots("от 60 метров")["area_min"], 60)

    def test_typos(self):
        self.assertEqual(slots("кваритру")["ptype"], "apartment")
        self.assertEqual(slots("до 80 тысч")["price_max"], 80000)
        self.assertEqual(slots("арнда")["deal"], "rent")

    def test_examples_of_section_16(self):
        got = nlu.parse("Куплю трёшку в Джале до 120 тысяч", model=None)
        self.assertEqual(got.intent, "search")
        self.assertEqual({k: got.slots[k] for k in ("deal", "rooms", "district", "price_max")},
                         {"deal": "sale", "rooms": ["3"], "district": ["Джал"], "price_max": 120000})
        got = nlu.parse("2к кв юг2 аренда 400", model=None).slots
        self.assertEqual((got["deal"], got["rooms"], got["district"], got["price_max"]), ("rent", ["2"], ["Юг-2"], 400))
        got = nlu.parse("а если до 150 тысяч?", model=None)
        self.assertEqual((got.intent, got.slots["price_max"]), ("refine", 150000))
        got = nlu.parse("этаж низкий", model=None)
        self.assertEqual((got.intent, got.slots["reason"]), ("reaction", "floor_low"))

    def test_budget_reading_depends_on_deal(self):
        self.assertEqual(dialog.to_usd(80, None, "sale"), 80000)
        self.assertEqual(dialog.to_usd(400, None, "rent"), 400)
        self.assertLess(dialog.to_usd(30000, None, "rent"), 1000)  # 30 тысяч в аренде это сомы
        self.assertLess(dialog.to_usd(30, None, "rent"), 1000)


class Policy(Base):
    def test_one_question_at_a_time(self):
        prop()
        state, reply = self.talk("Хочу двушку в Джале")
        self.assertEqual(reply["text"].count("?"), 1)
        self.assertIn("покупаете", reply["text"])
        self.assertEqual(reply["shown_ids"], [])
        reply = dialog.respond(state, "покупка")
        self.assertEqual(reply["text"].count("?"), 1)
        self.assertIn("бюджет", reply["text"])
        reply = dialog.respond(state, "до 100 тысяч")
        self.assertEqual(len(reply["shown_ids"]), 1)

    def test_short_answer_uses_expected_question(self):
        prop()
        state, _ = self.talk("Куплю двушку в Джале")
        self.assertEqual(state["expect"], "budget")
        reply = dialog.respond(state, "100")
        self.assertEqual(reply["intent"], "refine")
        self.assertEqual(len(reply["shown_ids"]), 1)  # «100» при покупке читается как 100 тысяч

    def test_any_budget(self):
        prop()
        state, _ = self.talk("Куплю двушку")
        reply = dialog.respond(state, "не важно")
        self.assertEqual(len(reply["shown_ids"]), 1)
        self.assertTrue(state["budget_any"])

    def test_many_results_ask_best_feature(self):
        for i in range(40):  # район делит поровну, ремонт и материал одинаковы: спросить надо про район
            prop(district="Джал" if i % 2 else "Центр", floor=3)
        state, reply = self.talk("Куплю двушку до 100 тысяч")
        self.assertEqual(state["expect"], "district")
        self.assertIn("Какой район", reply["text"])
        self.assertEqual(len(reply["shown_ids"]), dialog.SHOW)
        self.assertIn("Нашёл 40", reply["text"])

    def test_no_results_counts_really(self):
        for price in (60000, 70000, 80000, 200000):
            prop(price_usd=price)
        state, reply = self.talk("Куплю двушку в Джале до 50 тысяч")
        self.assertEqual(reply["shown_ids"], [])
        self.assertIn("сужает бюджет", reply["text"])
        self.assertIn("поднять его на $30 000", reply["text"].replace(" ", " "))
        self.assertIn("появится 3 варианта", reply["text"])
        reply = dialog.respond(state, "да")
        self.assertEqual(len(reply["shown_ids"]), 3)

    def test_no_results_names_other_condition(self):
        prop(district="Центр", price_usd=60000)
        prop(district="Центр", price_usd=70000)
        _, reply = self.talk("Куплю двушку в Джале до 100 тысяч")
        self.assertIn("Сильнее всего сужает условие «район: Джал»", reply["text"])
        self.assertIn("появится 2 варианта", reply["text"])

    def test_no_results_tries_two_conditions(self):
        prop(deal_type="rent", district="Центр", rooms=2, price_usd=900)
        state, reply = self.talk("сниму двушку в Джале до 400 долларов")
        self.assertIn("Если убрать условия", reply["text"])
        self.assertEqual(reply["offer"]["count"], 1)
        self.assertEqual(hard_count(state, reply["offer"]), 1)
        self.assertEqual(len(dialog.respond(state, "да")["shown_ids"]), 1)

    def test_no_results_when_nothing_helps(self):
        state, reply = self.talk("сниму двушку в Джале до 400 долларов")
        self.assertIn("не помогает", reply["text"])
        self.assertIsNone(reply["offer"])

    def test_rejected_with_reason_is_not_shown_again(self):
        low = prop(floor=1, price_usd=50000)
        high = prop(floor=7, price_usd=95000)
        state, reply = self.talk("Куплю двушку в Джале до 100 тысяч")
        state["last"] = [low.pk, high.pk]
        reply = dialog.respond(state, "этаж низкий")
        self.assertEqual(reply["intent"], "reaction")
        self.assertIn(low.pk, state["rejected"])
        self.assertEqual(state["cond"]["floor_min"], 2)
        self.assertEqual(reply["shown_ids"], [high.pk])
        self.assertIn("этаж от 2", reply["text"])
        reply = dialog.respond(state, "а если до 200 тысяч?")
        self.assertNotIn(low.pk, reply["shown_ids"])

    def test_price_change_keeps_other_conditions(self):
        prop(price_usd=140000)
        state, reply = self.talk("Куплю двушку в Джале до 100 тысяч")
        self.assertEqual(reply["shown_ids"], [])
        reply = dialog.respond(state, "а если до 150 тысяч?")
        self.assertEqual(state["cond"]["district"], ["Джал"])
        self.assertEqual(len(reply["shown_ids"]), 1)

    def test_deal_change_drops_budget(self):
        prop()
        state, _ = self.talk("Куплю двушку в Джале до 100 тысяч")
        reply = dialog.respond(state, "а если снять?")
        self.assertEqual(state["cond"]["deal"], "rent")
        self.assertNotIn("price_max", state["cond"])
        self.assertIn("бюджет", reply["text"])

    def test_sale_and_rent_not_mixed(self):
        sale, rent = prop(), prop(deal_type="rent", price_usd=500)
        _, reply = self.talk("сниму двушку в Джале до 600 долларов")
        self.assertEqual(reply["shown_ids"], [rent.pk])
        self.assertNotIn(sale.pk, reply["shown_ids"])

    def test_dirty_listings_are_not_offered(self):
        good = prop()
        prop(is_outlier=True)
        prop(geo_suspect=True)
        prop(duplicate_of=good)
        prop(is_active=False)
        _, reply = self.talk("Куплю двушку в Джале до 100 тысяч")
        self.assertEqual(reply["shown_ids"], [good.pk])

    def test_reset(self):
        prop()
        state, reply = self.talk("Куплю двушку в Джале до 100 тысяч", "начать заново")
        self.assertEqual(reply["intent"], "reset")
        self.assertEqual(state["cond"], {})
        self.assertEqual(state["last"], [])

    def test_off_topic_and_unknown(self):
        state = dialog.new_state()
        state["cond"] = {"deal": "sale"}
        with mock.patch("assistant.nlu.decide", return_value=("off_topic", 0.9)):
            reply = dialog.respond(state, "какая завтра погода")
        self.assertIn("только с подбором", reply["text"])
        self.assertEqual(state["cond"], {"deal": "sale"})
        self.assertTrue(reply["understood"])
        _, reply = self.talk("ыыы ааа")
        self.assertFalse(reply["understood"])
        self.assertIn("Не понял", reply["text"])

    def test_no_enthusiasm_or_person(self):
        for text in (dialog.INTRO,):
            self.assertIn("не человек", text)
            for word in ("умный", "ИИ", "отлично", "!"):
                self.assertNotIn(word, text)


class Ranking(Base):
    def test_wish_lifts_but_does_not_filter(self):
        euro = prop(condition="euro", price_usd=99000, est_diff_pct=10)
        plain = prop(condition="pso", price_usd=80000, est_diff_pct=-5)
        state, reply = self.talk("Куплю двушку в Джале до 100 тысяч евроремонт")
        self.assertEqual(reply["shown_ids"], [euro.pk, plain.pk])
        self.assertIn("Нашёл 2", reply["text"])
        self.assertIn("Евроремонт".lower(), reply["text"])

    def test_cheaper_than_estimate_goes_first_and_is_explained(self):
        dear = prop(est_diff_pct=20, est_ppm2=1000)
        cheap = prop(est_diff_pct=-12, est_ppm2=1800)
        state, reply = self.talk("Куплю двушку в Джале до 100 тысяч")
        self.assertEqual(reply["shown_ids"][0], cheap.pk)
        self.assertIn("оценка модели, не гарантия цены", reply["text"])
        card = dialog.cards(state, [cheap.pk, dear.pk])
        self.assertTrue(any("дешевле оценки модели" in part for part in card[0]["why"]))
        self.assertEqual(card[1]["est_label"], "на 20% дороже оценки модели")

    def test_exact_address_goes_before_street(self):
        street = prop(geo_precision="street")
        exact = prop()
        _, reply = self.talk("Куплю двушку в Джале до 100 тысяч")
        self.assertEqual(reply["shown_ids"], [exact.pk, street.pk])


class Answers(Base):
    def setUp(self):
        super().setUp()
        self.day = date(2026, 11, 2)
        dim_date(self.day)
        patcher = mock.patch("assistant.dialog.latest_date", return_value=self.day)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mart(self, district, count, median=1500.0, deal="sale"):
        FactDistrictPriceDaily.objects.create(date_id=date_key(self.day), district=district, deal_type=deal, property_type="all", rooms_group="all",
                                              count=count, median_ppm2=median, mean_ppm2=median, p25=median - 100, p75=median + 100, median_area=60, median_price=90000)

    def test_estimate_uses_shown_option(self):
        prop(price_usd=100000, area=60, est_ppm2=1500, est_low=1400, est_high=1600, est_diff_pct=11)
        state, _ = self.talk("Куплю двушку в Джале до 120 тысяч")
        reply = dialog.respond(state, "выгодна ли цена 95 тысяч за эту квартиру")
        self.assertEqual(reply["intent"], "estimate")
        self.assertIn("$95 000", reply["text"].replace(" ", " "))
        self.assertIn("оценки $90 000", reply["text"].replace(" ", " "))
        self.assertIn("на 6% выше", reply["text"])
        self.assertIn("Оценка модели, не гарантия цены", reply["text"])

    def test_estimate_without_model_says_so(self):
        prop()
        self._mart("Джал", 10)
        state, _ = self.talk("Куплю двушку в Джале до 120 тысяч")
        reply = dialog.respond(state, "выгодна ли цена 95 тысяч за эту квартиру")
        self.assertIn("Оценки модели по этому варианту пока нет", reply["text"])
        self.assertIn("медиана 1 500", reply["text"].replace("\xa0", " "))

    def test_estimate_without_shown_option(self):
        _, reply = self.talk("выгодна ли цена 95 тысяч за эту квартиру")
        self.assertIn("показанного варианта", reply["text"])

    def test_district_price_reads_mart(self):
        self._mart("Джал", 10)
        self._mart("Центр", 3)
        _, reply = self.talk("сколько стоит метр в Джале")
        self.assertEqual(reply["intent"], "district_price")
        self.assertIn("медиана 1 500", reply["text"].replace("\xa0", " "))
        _, reply = self.talk("какая средняя цена в центре")
        self.assertIn("мало данных", reply["text"])

    def test_forecast_reads_table(self):
        FactForecast.objects.create(scope="district", key="Джал", deal_type="sale", target_month=date(2027, 2, 1), horizon=3, ppm2_pred=1600, ppm2_low=1500, ppm2_high=1700,
                                    model_version="v1", algorithm="ets", quality="preliminary", created_on=self.day)
        _, reply = self.talk("прогноз по Джалу на 3 месяца")
        self.assertEqual(reply["intent"], "forecast")
        self.assertIn("1 600", reply["text"].replace("\xa0", " "))
        self.assertIn("предварительный", reply["text"])
        self.assertIn("Оценка модели, не гарантия цены", reply["text"])
        _, reply = self.talk("прогноз по Тунгучу на 3 месяца")
        self.assertIn("прогноза", reply["text"].lower())

    def test_no_forecast(self):
        _, reply = self.talk("прогноз цен на полгода")
        self.assertIn("пока нет", reply["text"])

    def test_compare_shown(self):
        prop(price_usd=80000, area=60)
        prop(price_usd=90000, area=80)
        state, _ = self.talk("Куплю двушку в Джале до 100 тысяч")
        reply = dialog.respond(state, "сравни первый и второй")
        self.assertEqual(reply["intent"], "compare")
        self.assertIn("Дешевле за метр", reply["text"])

    def test_like_is_remembered(self):
        item = prop()
        state, _ = self.talk("Куплю двушку в Джале до 100 тысяч")
        reply = dialog.respond(state, "первый нравится")
        self.assertEqual(state["liked"], [item.pk])
        self.assertIn("Отметил", reply["text"])
        self.assertEqual(state["prefs"]["district"], {"Джал": 1})


class Page(Base):
    def test_open_does_not_create_session(self):
        response = self.client.get(reverse("chat"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Например")
        self.assertEqual(ChatSession.objects.count(), 0)

    def test_message_redirects_to_anchor_and_shows_option(self):
        item = prop(address="Токтогула <b>1</b>")
        response = self.client.post(reverse("chat"), {"message": "Куплю двушку в Джале до 100 тысяч"})
        self.assertRedirects(response, reverse("chat") + "#last", fetch_redirect_response=False)
        page = self.client.get(reverse("chat"))
        self.assertContains(page, 'id="last"')
        self.assertContains(page, reverse("listing", args=[item.pk]))
        self.assertContains(page, "Почему подходит")
        self.assertNotContains(page, "<b>1</b>")
        self.assertContains(page, "Токтогула &lt;b&gt;1&lt;/b&gt;")
        self.assertContains(page, "chat-points")

    def test_buttons(self):
        item = prop()
        self.client.post(reverse("chat"), {"message": "Куплю двушку в Джале до 100 тысяч"})
        self.client.post(reverse("chat"), {"action": "dislike", "property_id": item.pk, "reason": "price_high"})
        session = ChatSession.objects.get()
        state = dialog.load(session)
        self.assertIn(item.pk, state["rejected"])
        self.assertEqual(state["cond"]["currency"], "usd")
        self.client.post(reverse("chat"), {"action": "drop", "key": "budget"})
        self.assertNotIn("price_max", dialog.load(session)["cond"])
        self.client.post(reverse("chat"), {"action": "reset"})
        self.assertEqual(dialog.load(session)["cond"], {})

    def test_feedback_only_for_shown(self):
        other = prop()
        self.client.post(reverse("chat"), {"message": "привет"})
        self.client.post(reverse("chat"), {"action": "like", "property_id": other.pk})
        self.assertEqual(dialog.load(ChatSession.objects.get())["liked"], [])

    def test_csrf_is_kept(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.post(reverse("chat"), {"message": "привет"}).status_code, 403)
        client.get(reverse("chat"))
        token = client.cookies["csrftoken"].value
        self.assertEqual(client.post(reverse("chat"), {"message": "привет", "csrfmiddlewaretoken": token}).status_code, 302)

    def test_event_written_without_phone(self):
        self.client.post(reverse("chat"), {"message": "ыыы мой номер +996 555 123 456"})
        event = FactChatEvent.objects.get()
        self.assertFalse(event.understood)
        self.assertEqual(event.intent, "unknown")
        self.assertNotIn("555", event.text)
        self.assertNotIn("555", ChatMessage.objects.filter(role="user").first().text)
        self.assertEqual(event.date, timezone.localdate())
        self.assertEqual(event.session_id, str(ChatSession.objects.get().pk))

    def test_mask_keeps_money(self):
        for text in ("до 100 000", "от 100000 до 200000", "50 000-80 000", "до 1 500 000", "500 000 долларов"):
            self.assertEqual(dialog.mask(text), text)
        self.assertNotIn("555", dialog.mask("звоните 0555 12 34 56"))
        self.assertNotIn("@", dialog.mask("почта a.b@mail.kg"))

    def test_event_keeps_slots_and_shown(self):
        item = prop()
        self.client.post(reverse("chat"), {"message": "Куплю двушку в Джале до 100 тысяч"})
        event = FactChatEvent.objects.get()
        self.assertTrue(event.understood)
        self.assertEqual(event.shown_ids, [item.pk])
        self.assertEqual(event.slots["deal"], "sale")
        self.client.post(reverse("chat"), {"action": "like", "property_id": item.pk})
        self.assertEqual(FactChatEvent.objects.filter(clicked_id=item.pk).count(), 1)

    def test_page_throttled(self):
        for _ in range(20):
            self.client.post(reverse("chat"), {"message": "привет"})
        self.client.post(reverse("chat"), {"message": "привет"})
        self.assertEqual(ChatMessage.objects.filter(role="user").count(), 20)

    def test_profile_needs_login_and_consent(self):
        user = User.objects.create_user("buyer", password="x")
        self.client.post(reverse("chat"), {"action": "profile", "consent": "1"})
        self.assertEqual(ChatSession.objects.filter(save_profile=True).count(), 0)
        self.client.force_login(user)
        self.client.post(reverse("chat"), {"message": "Куплю двушку"})
        self.assertIsNone(ChatSession.objects.get().user)  # без согласия диалог с пользователем не связан
        self.client.post(reverse("chat"), {"action": "profile", "consent": "1"})
        self.assertEqual(ChatSession.objects.get().user, user)
        new = dialog.open_session(user)
        self.assertEqual(new.state["cond"]["rooms"], ["2"])
        self.client.post(reverse("chat"), {"action": "delete_profile"})
        self.assertEqual(ChatSession.objects.filter(user=user).count(), 0)
        self.assertEqual(dialog.open_session(user).state["cond"], {})


class Api(Base):
    def post(self, url, **data):
        return self.client.post(reverse(url), data, content_type="application/json")

    def test_chat(self):
        item = prop()
        response = self.post("api_chat", message="Куплю двушку в Джале до 100 тысяч")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["highlight"], [item.pk])
        self.assertEqual(body["options"][0]["id"], item.pk)
        self.assertTrue(any("Джал" in c["label"] for c in body["conditions"]))
        again = self.post("api_chat", message="не первый", session_id=body["session_id"]).json()
        self.assertEqual(again["session_id"], body["session_id"])
        self.assertTrue(any("не первый" in c["label"] for c in again["conditions"]))

    def test_errors_have_code_and_message(self):
        for data, code, status in (({}, "empty_message", 400), ({"message": "x" * 501}, "long_message", 400),
                                   ({"message": "привет", "session_id": "abc"}, "bad_session", 400),
                                   ({"message": "привет", "session_id": "9f1c8a50-0000-4000-8000-000000000000"}, "no_session", 404)):
            response = self.post("api_chat", **data)
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json()["code"], code)
            self.assertTrue(response.json()["message"])

    def test_feedback(self):
        item = prop(floor=2)
        session_id = self.post("api_chat", message="Куплю двушку в Джале до 100 тысяч").json()["session_id"]
        response = self.post("api_chat_feedback", session_id=session_id, property_id=item.pk, reaction="dislike", reason="floor_low")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any("этаж" in c["label"] for c in response.json()["conditions"]))
        self.assertNotIn(item.pk, response.json()["highlight"])
        for data, code in (({"reaction": "meh", "property_id": item.pk}, "bad_reaction"), ({"reaction": "like", "property_id": "x"}, "bad_property"),
                           ({"reaction": "like", "property_id": item.pk, "reason": "zzz"}, "bad_reason")):
            self.assertEqual(self.post("api_chat_feedback", session_id=session_id, **data).json()["code"], code)
        self.assertEqual(self.post("api_chat_feedback", session_id=session_id, property_id=999999, reaction="like").status_code, 404)

    def test_csrf_for_anonymous(self):
        client = Client(enforce_csrf_checks=True)
        response = client.post(reverse("api_chat"), {"message": "привет"}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "permission_denied")
        client.get(reverse("chat"))
        token = client.cookies["csrftoken"].value
        response = client.post(reverse("api_chat"), {"message": "привет"}, content_type="application/json", headers={"X-CSRFToken": token})
        self.assertEqual(response.status_code, 200)

    def test_throttle(self):
        codes = [self.post("api_chat", message="привет").status_code for _ in range(21)]
        self.assertEqual(codes[:20], [200] * 20)
        self.assertEqual(codes[20], 429)


class Model(Base):
    def test_works_without_model_row(self):
        self.assertIsNone(nlu.load_model())
        self.assertIn("работают правила", nlu.mode())
        self.assertEqual(nlu.parse("Куплю двушку в центре до 100 тысяч").intent, "search")

    def test_works_when_file_is_missing(self):
        ModelVersion.objects.create(kind="chat", version="chat-gone", algorithm="tfidf+logreg", status="active", artifact=str(Path(tempfile.gettempdir()) / "нет-такого.joblib"))
        self.assertIsNone(nlu.load_model())
        self.assertIn("не найден", nlu.mode())
        self.assertEqual(nlu.parse("Куплю двушку в центре до 100 тысяч").intent, "search")

    def test_train_command_saves_version_and_model_is_used(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, override_settings(MODELS_DIR=Path(folder), MLFLOW_TRACKING_URI=""):
            call_command("train_chat", templates=500, verbosity=0)
            row = ModelVersion.objects.get(kind="chat")
            self.assertEqual(row.status, "active")
            self.assertEqual(row.deal_type, "")
            self.assertTrue(Path(row.artifact).exists())
            for key in ("macro_f1", "slot_f1", "handwritten_test", "template_test"):
                self.assertIn(key, row.metrics)
            self.assertIsNotNone(nlu.load_model())
            self.assertEqual(nlu.mode(), row.version)
            got = nlu.parse("какая завтра погода и пробки")
            self.assertIn(got.intent, nlu.INTENTS + ["unknown"])
            call_command("train_chat", templates=500, verbosity=0)  # повторный запуск не плодит версии
            self.assertEqual(ModelVersion.objects.filter(kind="chat").count(), 1)
        nlu._model_cache = (None, None)

    def test_fit_small(self):
        rows = [{"text": t, "intent": i, "source": "template"} for t, i in (("куплю двушку", "search"), ("ищу трёшку", "search"), ("какая погода", "off_topic"), ("расскажи шутку", "off_topic"))]
        model = corpus.fit_rows(rows)
        self.assertEqual(set(model.classes_), {"search", "off_topic"})


class Corpus(Base):
    def test_sizes(self):
        rows = corpus.generate()
        self.assertGreaterEqual(len(rows), 3000)
        self.assertEqual({r["source"] for r in rows}, {"template"})
        self.assertEqual({r["intent"] for r in rows}, set(nlu.INTENTS))
        phrases = corpus.read_phrases()
        self.assertGreaterEqual(len(phrases), 200)
        self.assertEqual({r["intent"] for r in phrases}, set(nlu.INTENTS))
        self.assertTrue(all(r["source"] in corpus.HUMAN_SOURCES for r in phrases))

    def test_split_has_no_overlap_and_supports_people(self):
        rows = corpus.generate(600) + corpus.read_phrases() + [{"text": f"реплика человека {i}", "intent": "search", "slots": {}, "source": "people"} for i in range(40)]
        parts = corpus.split(rows)
        seen = [nlu.clean(r["text"]) for part in parts.values() for r in part]
        self.assertEqual(len(seen), len(set(seen)))
        total = sum(len(p) for p in parts.values())
        self.assertAlmostEqual(len(parts["train"]) / total, 0.7, delta=0.03)
        self.assertEqual(sum(r["source"] == "people" for r in parts["test"]), 6)
        for row in parts["test"]:
            self.assertIn(row["intent"], nlu.INTENTS)

    def test_slot_pairs_ignore_order(self):
        self.assertEqual(corpus._pairs({"rooms": ["3", "2"], "price_max": 100000.0}), corpus._pairs({"rooms": ["2", "3"], "price_max": 100000}))


class Eval(Base):
    def test_scenarios_are_thirty_and_run_without_writing(self):
        self.assertEqual(len(scenarios.SCENARIOS), 30)
        for i in range(6):
            prop(price_usd=70000 + i)
        before = (FactChatEvent.objects.count(), ChatMessage.objects.count(), ChatSession.objects.count())
        summary, results = scenarios.run_all()
        self.assertEqual(before, (FactChatEvent.objects.count(), ChatMessage.objects.count(), ChatSession.objects.count()))
        self.assertEqual(summary["scenarios"], 30)
        self.assertGreater(sum(r["success"] for r in results), 0)
        self.assertGreater(summary["search_reached"], 0)

    def test_command_without_arguments_on_empty_base(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, override_settings(DATA_DIR=Path(folder)):
            call_command("chat_eval", verbosity=0, stdout=open(Path(folder) / "out.txt", "w", encoding="utf-8"))
            self.assertTrue((Path(folder) / "chat_eval.json").exists())

    def test_suitable_checks_the_base_not_the_parser(self):
        item = prop(price_usd=130000)
        self.assertFalse(scenarios.suitable(item, {"deal": "sale", "price_max": 100000}))
        self.assertTrue(scenarios.suitable(item, {"deal": "sale", "price_max": 150000}))
        self.assertFalse(scenarios.suitable(item, {"deal": "rent"}))
