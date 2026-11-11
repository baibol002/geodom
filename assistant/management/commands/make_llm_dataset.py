import json
from collections import Counter

from django.conf import settings
from django.core.management.base import BaseCommand

from assistant import llm_data, nlu


class Command(BaseCommand):
    help = "Собрать обучающие диалоги GeoDom AI (настоящие вызовы инструментов на нашей базе) и проверочные реплики"

    def add_arguments(self, parser):
        parser.add_argument("--search", type=int, default=1400, help="сколько реплик поиска одной фразой")

    def handle(self, *args, **o):
        folder = settings.AI_DIR / "datasets" / "llm"
        folder.mkdir(parents=True, exist_ok=True)
        check = llm_data.eval_rows()
        banned = {nlu.clean(r["text"]) for r in check}
        train = [r for r in llm_data.build(o["search"]) if nlu.clean(r["messages"][r["train_from"] - 1]["content"]) not in banned]
        for name, rows in (("train", train), ("eval", check)):
            with open(folder / f"{name}.jsonl", "w", encoding="utf-8") as f:
                for row in rows:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.stdout.write(f"Обучение: {len(train)} диалогов {dict(Counter(r['kind'] for r in train))}")
        self.stdout.write(f"Проверка: {len(check)} рукописных реплик {dict(Counter(r['intent'] for r in check))}")
        self.stdout.write(f"Папка: {folder}")
