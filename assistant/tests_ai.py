import io
import shutil
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from assistant import llm, tools, vision
from assistant.models import AiMessage
from pricing.models import ModelVersion
from realty.models import Property


def listing(pk, **changes):
    values = dict(source="house", external_id=str(pk), deal_type="sale", property_type="apartment", price_usd=80000, area=60,
                  price_per_m2=1333, rooms=2, district="Джал", address=f"Киевская {pk}", geo_precision="exact",
                  lat=42.87, lng=74.6, is_active=True)
    values.update(changes)
    return Property.objects.create(**values)


def reply(content="", calls=None):
    response = mock.Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"message": {"role": "assistant", "content": content, "tool_calls": calls or []}}
    return response


def jpeg():
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), (180, 170, 150)).save(buffer, "JPEG")
    return buffer.getvalue()


class LlmTests(TestCase):
    def test_model_calls_search_tool_and_answers_with_cards(self):
        listing(1)
        listing(2, rooms=3)
        call = {"function": {"name": "search_listings", "arguments": {"deal": "sale", "rooms": 2, "district": "Джал"}}}
        with mock.patch("assistant.llm.requests.post", side_effect=[reply(calls=[call]), reply("Нашёл одну двушку в Джале.")]) as post:
            answer = llm.answer([], "двушка в Джале")
        self.assertEqual(answer["text"], "Нашёл одну двушку в Джале.")
        self.assertEqual([c["id"] for c in answer["cards"]], [Property.objects.get(external_id="1").pk])
        self.assertEqual(answer["tools"], ["search_listings"])
        sent = post.call_args_list[1].kwargs["json"]["messages"]
        self.assertEqual(sent[-1]["role"], "tool")
        self.assertIn('"total": 1', sent[-1]["content"])

    def test_status_explains_when_ollama_is_down(self):
        with mock.patch("assistant.llm.requests.get", side_effect=requests.ConnectionError):
            working, text = llm.status()
        self.assertFalse(working)
        self.assertIn("Ollama", text)

    def test_estimate_tool_uses_price_model(self):
        result = {"total": 90000, "low": 80000, "high": 100000, "ppm2": 1500, "district": "Джал"}
        with mock.patch("pricing.service.predict_one", return_value={**result, "total_low": 80000, "total_high": 100000,
                                                                      "hex_median": 1400, "version": "A", "contributions": []}):
            out = tools.estimate_price(60, district="джал")
        self.assertEqual((out["price_usd"], out["range_usd"]), (90000, [80000, 100000]))


class ChatPageTests(TestCase):
    def test_empty_chat_shows_suggestions(self):
        with mock.patch("assistant.llm.status", return_value=(False, "Ollama не отвечает.")):
            response = self.client.get(reverse("ai_chat"))
        self.assertContains(response, "Здравствуйте")
        self.assertContains(response, "chip-btn")
        self.assertContains(response, "простой подборщик")

    def test_without_ollama_simple_assistant_answers(self):
        listing(1)
        with mock.patch("assistant.llm.status", return_value=(False, "Ollama не отвечает.")):
            self.client.post(reverse("ai_chat"), {"message": "Куплю двушку в Джале до 100 тысяч"})
        bot = AiMessage.objects.filter(role="assistant").get()
        self.assertTrue(bot.text)
        self.assertEqual(AiMessage.objects.filter(role="user").get().text, "Куплю двушку в Джале до 100 тысяч")
        self.assertContains(self.client.get(reverse("ai_chat")), bot.text[:20])

    def test_working_model_answer_is_stored(self):
        with mock.patch("assistant.llm.status", return_value=(True, "ok")), \
                mock.patch("assistant.llm.answer", return_value={"text": "Привет", "cards": [], "image": None, "tools": []}):
            self.client.post(reverse("ai_chat"), {"message": "hello"})
        self.assertEqual(AiMessage.objects.get(role="assistant").text, "Привет")

    def test_camera_page_opens(self):
        self.assertContains(self.client.get(reverse("ai_camera")), "Включить камеру")
        self.assertContains(self.client.get(reverse("ai")), "Сколько стоит квартира")


@override_settings(CLIP_MODEL="")
class VisionTests(TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        vision.reset()
        self.addCleanup(vision.reset)

    def test_without_weights_the_answer_explains_why(self):
        with override_settings(RENOVATION_CNN=self.folder / "none.pt"):
            response = self.client.post(reverse("ai_photo"), {"photo": io.BytesIO(jpeg())})
        self.assertIn("не обучена", response.json()["error"])

    def test_trained_weights_give_one_of_four_classes(self):
        import torch
        path = self.folder / "renovation_cnn.pt"
        torch.save({"state_dict": vision.build(vision.CLASSES).state_dict(), "classes": vision.CLASSES}, path)
        with override_settings(RENOVATION_CNN=path):
            result = vision.classify(jpeg())
            frame = io.BytesIO(jpeg())
            frame.name = "frame.jpg"
            answer = self.client.post(reverse("ai_photo"), {"photo": frame}).json()
        self.assertIn(result["code"], vision.CLASSES)
        self.assertAlmostEqual(sum(result["probs"].values()), 1, places=3)
        self.assertIn(answer["code"], vision.CLASSES)

    def test_not_a_room_is_not_graded(self):
        import torch
        path = self.folder / "renovation_cnn.pt"
        torch.save({"state_dict": vision.build(vision.CLASSES).state_dict(), "classes": vision.CLASSES}, path)
        with override_settings(RENOVATION_CNN=path),                 mock.patch("assistant.vision.scene", return_value=("снимок экрана компьютера или телефона", 0.9)):
            result = tools.analyze_photo(io.BytesIO(jpeg()))
        self.assertIn("снимок экрана", result["error"])
        self.assertNotIn("condition", result)

    def test_generation_is_off_without_flag(self):
        with override_settings(HEAVY_AI=False):
            result, url = tools.generate_renovation(io.BytesIO(jpeg()))
        self.assertIsNone(url)
        self.assertIn("GEODOM_HEAVY_AI", result["error"])


class CommandTests(TestCase):
    def test_train_price_model_prints_mae_and_r2(self):
        ModelVersion.objects.create(kind="valuation", deal_type="sale", version="A-sale-1", algorithm="lightgbm", status="active",
                                    metrics={"algorithms": {"lightgbm": {"mae": 174.5, "r2": 0.36, "mape": 11.6}}})
        out = StringIO()
        with mock.patch("pricing.management.commands.train_price_model.call_command"):
            call_command("train_price_model", stdout=out)
        self.assertIn("MAE 174.5", out.getvalue())
        self.assertIn("R² 0.360", out.getvalue())

    def test_photo_collection_needs_permission(self):
        with override_settings(ENABLED_SOURCES=[]), self.assertRaises(CommandError):
            call_command("collect_photos")

    def test_predict_price_compares_with_seller_price(self):
        from pricing.service import predict_price
        fake = {"total": 100000, "total_low": 90000, "total_high": 110000, "ppm2": 1600, "hex_median": 1500, "district": "Джал",
                "version": "A", "contributions": []}
        with mock.patch("pricing.service.predict_one", return_value=fake):
            r = predict_price(62, 42.87, 74.6, price=80000)
        self.assertAlmostEqual(r["diff_pct"], -20)


class FollowupTests(TestCase):
    def test_question_of_simple_assistant_gets_answer_buttons(self):
        from assistant import ai_views
        ask = AiMessage(role="assistant", text="Вы покупаете или снимаете?", tools=[], cards=[])
        self.assertEqual(ai_views.followups(ask), ["Купить", "Снять"])
        shown = AiMessage(role="assistant", text="Нашёл варианты", tools=[], cards=[{"district": "Джал"}])
        self.assertIn("Какие цены в районе Джал?", ai_views.followups(shown))


class RenovationCostTests(TestCase):
    """Сумму ремонта считает программа: площадь берётся из слов пользователя, а не придумывается моделью."""

    def ask(self, history, text, calls=None, said="ответ модели"):
        steps = ([reply(calls=calls)] if calls else []) + [reply(said)]
        with mock.patch("assistant.llm.requests.post", side_effect=steps),                 mock.patch("realty.validator.usd_rate", return_value=87.5):
            return llm.answer(history, text)

    def cost_call(self, **args):
        return [{"function": {"name": "renovation_cost", "arguments": args}}]

    def test_invented_area_is_replaced_by_question(self):
        answer = self.ask([], "сколько стоит сделать ремонт?", self.cost_call(area=10, level="euro"), "2 000–3 500 тыс. сом")
        self.assertEqual(answer["text"], llm.ASK_AREA)

    def test_area_from_user_and_correct_sum(self):
        answer = self.ask([], "евроремонт 10 м2 сколько стоит", self.cost_call(area=10), "2 000–3 500 тыс. сом")
        self.assertIn("200–350 тыс. сом", answer["text"])

    def test_level_change_after_cost_uses_previous_area(self):
        history = [("user", "косметический ремонт 60 м2"),
                   ("assistant", "Косметический ремонт 60 м² ... (12 000–18 000 сом за м²) ...")]
        answer = self.ask(history, "а премиум?", said="Прогноз медианы за м²: ...")
        self.assertEqual(answer["tools"], ["renovation_cost"])
        self.assertIn("2 400–4 800 тыс. сом", answer["text"])

    def test_bare_number_after_area_question(self):
        answer = self.ask([("assistant", llm.ASK_AREA)], "15", self.cost_call(area=15))
        self.assertIn("300–525 тыс. сом", answer["text"])

    def test_area_with_photo_request_adds_cost(self):
        calls = [{"function": {"name": "generate_renovation", "arguments": {}}}]
        with mock.patch("assistant.tools.generate_renovation", return_value=({"image": "/media/x.png"}, "/media/x.png")):
            answer = self.ask([], "сделай евроремонт, комната 20 квадратов", calls,
                              "Готово. Сколько квадратных метров эта комната?")
        self.assertEqual(answer["tools"], ["generate_renovation", "renovation_cost"])
        self.assertIn("400–700 тыс. сом", answer["text"])
        self.assertNotIn("Сколько квадратных", answer["text"])

    def test_area_is_asked_after_picture(self):
        calls = [{"function": {"name": "generate_renovation", "arguments": {}}}]
        with mock.patch("assistant.tools.generate_renovation", return_value=({"image": "/media/x.png"}, "/media/x.png")):
            answer = self.ask([], "сделай евроремонт", calls, "Вот вариант ремонта.")
        self.assertTrue(answer["text"].endswith(llm.ASK_AREA))

    def test_bare_number_is_not_area_without_question(self):
        self.assertIsNone(llm.find_area("18"))
        self.assertIsNone(llm.find_area("2 комнаты"))
        self.assertEqual(llm.find_area("около 25 кв"), 25)


class SearchDealTests(TestCase):
    def test_sale_and_rent_are_not_mixed_without_deal(self):
        listing(1)
        listing(2, deal_type="rent", price_usd=500, price_per_m2=8)
        self.assertEqual([c["deal_type"] for c in tools.search_listings(price_max=90000)[1]], ["sale"])
        self.assertEqual([c["deal_type"] for c in tools.search_listings(price_max=600)[1]], ["rent"])


class OwnModelsTests(TestCase):
    """Код вокруг своих моделей: данные для обучения, инструменты, подсказки. Сами веса здесь не нужны."""

    def test_market_stats_explains_missing_data_and_unknown_district(self):
        result = tools.market_stats("Несуществующий")
        self.assertIn("не найден", result["warning"])
        self.assertIn("мало объявлений", result["error"])
        self.assertEqual(result["forecast"], [])

    def test_search_filters_condition_and_first_floor(self):
        listing(1, condition="euro", floor=5)
        listing(2, condition="euro", floor=1)
        listing(3, condition="pso", floor=4)
        result, _ = tools.search_listings(condition=["euro"], not_first_floor=True)
        self.assertEqual(result["total"], 1)

    def test_history_keeps_shown_listings(self):
        cards = [{"title": "Киевская 1", "district": "Джал", "rooms": 2, "area": 60, "price_usd": 80000}]
        self.assertIn("1) Киевская 1, Джал, 2-комн., 60 м², 80000 $", llm.remember("Нашёл", cards))
        self.assertEqual(llm.remember("Привет"), "Привет")

    def test_slots_become_tool_arguments(self):
        from assistant.llm_data import search_args
        args = search_args({"deal": "rent", "ptype": "commercial", "rooms": ["2"], "district": ["Джал"], "price_max": 40000,
                            "currency": "kgs", "not_first": True})
        self.assertNotIn("property_type", args)
        self.assertEqual((args["rooms"], args["district"], args["not_first_floor"]), (2, "Джал", True))
        self.assertLess(args["price_max"], 1000)  # 40 000 сом в долларах
        self.assertIsNone(search_args({"landmark": "Вефа"}))

    def test_generation_prompt_is_english_with_trigger(self):
        from assistant import renovation
        text = renovation.prompt("скандинавский")
        self.assertIn("scandinavian", text)
        self.assertTrue(text.endswith("gdm renovation"))

    def test_checkpoint_remembers_architecture(self):
        import torch
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        path = folder / "renovation_cnn.pt"
        net = vision.build(vision.CLASSES, "mobilenet_v3_large")
        torch.save({"state_dict": net.state_dict(), "classes": vision.CLASSES, "arch": "mobilenet_v3_large"}, path)
        vision.reset()
        self.addCleanup(vision.reset)
        with override_settings(RENOVATION_CNN=path, CLIP_MODEL=""):
            self.assertIn(vision.classify(jpeg())["code"], vision.CLASSES)

    def test_dataset_archives_map_to_our_classes(self):
        import zipfile
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        for grade in ("Poor", "Excellent"):
            with zipfile.ZipFile(folder / f"{grade}.zip", "w") as archive:
                archive.writestr(f"{grade}/a.jpg", jpeg())
                archive.writestr(f"{grade}/b.jpg", jpeg())  # тот же снимок — дубль отбрасывается
        call_command("prepare_cnn_dataset", str(folder), out=str(folder / "out"), stdout=StringIO())
        self.assertEqual(len(list((folder / "out" / "pso").glob("*.jpg"))), 1)
        self.assertEqual(len(list((folder / "out" / "euro").glob("*.jpg"))), 0)  # тот же файл уже взят в pso
