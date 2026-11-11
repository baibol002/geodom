"""Обучение разбора реплик чата. Тест не участвует ни в обучении, ни в выборе параметра, метрики на нём считаются один раз."""
from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from assistant import corpus, nlu
from pricing.registry import data_hash, save
from warehouse.runlog import track

C_GRID = (3.0, 10.0, 30.0)


def _top_features(model, limit=12):
    """Самые весомые признаки модели: страница «Модели» показывает их как важность."""
    names = model.named_steps["features"].get_feature_names_out()
    weights = abs(model.named_steps["clf"].coef_).max(axis=0)
    top = weights.argsort()[::-1][:limit]
    return [[str(names[i]).split("__")[-1], float(weights[i])] for i in top]


class Command(BaseCommand):
    help = "Обучить намерения чата на корпусе проекта, посчитать метрики и записать версию модели"

    def add_arguments(self, parser):
        parser.add_argument("--templates", type=int, default=3400, help="Сколько реплик сгенерировать шаблонами")

    def handle(self, *args, **opts):
        with track("train_chat", "train_chat", source="assistant"):
            templates, phrases = corpus.generate(opts["templates"]), corpus.read_phrases()
            rows = templates + phrases
            settings.MODELS_DIR.mkdir(parents=True, exist_ok=True)
            corpus.write_jsonl(templates, settings.MODELS_DIR / "chat_corpus_template.jsonl")
            parts = corpus.split(rows)

            def of(part, *sources):
                return [r for r in parts[part] if r["source"] in sources]
            best_c, best = None, -1.0
            for c in C_GRID:  # параметр выбираем на проверочной части живых реплик, а не на шаблонах
                model = corpus.fit_rows(parts["train"], C=c)
                score = corpus.evaluate(of("val", *corpus.HUMAN_SOURCES), model)[0]["macro_f1"] or 0
                if score > best:
                    best_c, best = c, score
            model = corpus.fit_rows(parts["train"] + parts["val"], C=best_c)

            metrics, by_source = {"val_macro_f1": best}, {}
            for name, sources in (("handwritten_test", ("handwritten_dev",)), ("template_test", ("template",)), ("people_test", ("people",))):
                sample = of("test", *sources)
                if sample:
                    result = corpus.evaluate(sample, model)[0]
                    by_source[name] = result
                    metrics[name] = {"n": result["n"], "macro_f1": result["macro_f1"], "slot_f1": result["slots_f1"], "accuracy": result["accuracy"],
                                     "not_understood_share": result["not_understood_share"]}
            main = by_source.get("people_test") or by_source.get("handwritten_test") or {}
            metrics.update(macro_f1=main.get("macro_f1"), slot_f1=main.get("slots_f1"))

            version = f"chat-{timezone.localdate():%Y%m%d}-{data_hash(len(rows), [r['text'] for r in rows][:50], best_c)}"
            people = sum(r["source"] == "people" for r in rows)
            notes = (f"Шаблонов {len(templates)}, реплик вручную {len(phrases) - people}, реплик людей {people} (ТЗ требует не менее 500). "
                     "Главная метрика считается на вручную написанном тесте, шаблонный тест завышен: те же шаблоны есть в обучении.")
            row = save("chat", "", version, "tfidf+logreg", metrics=metrics, params={"C": best_c, "weight_human": 6.0, "split": "70/15/15", "by_intent": main.get("by_intent"), "by_slot": main.get("by_slot")},
                       importances=_top_features(model), data_version=f"{timezone.localdate()}, строк {len(rows)}", artifact=model, notes=notes)
            nlu.load_model()
            for name, part in by_source.items():
                self.stdout.write(f"{name}: n={part['n']} macro-F1={part['macro_f1']:.3f} F1 слотов={part['slots_f1']:.3f} «не понял»={part['not_understood_share']:.1f}%")
            self.stdout.write(f"Версия {row.version}, C={best_c}, строк {len(rows)}, файл {row.artifact}")
