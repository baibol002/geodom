"""Сравнить модели в Ollama на рукописных репликах, которых не было в обучении.

Смотрим первый ответ модели: вызвала ли нужный инструмент (или правильно обошлась без него)
и совпали ли ключевые параметры: сделка, комнаты, район, бюджет, тип жилья.
"""
import json
import time

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

from assistant import llm, tools
from assistant.tools import _district


def same(key, want, got):
    if got is None:
        return False
    if key == "district":
        return _district(str(got)) == _district(want)
    if key in ("price_max", "rooms"):
        try:
            return abs(float(got) - float(want)) <= 0.01 * float(want)
        except (TypeError, ValueError):
            return False
    return str(got) == str(want)


class Command(BaseCommand):
    help = "Точность выбора инструмента и параметров у моделей Ollama на отложенных репликах"

    def add_arguments(self, parser):
        parser.add_argument("models", nargs="+", help="например qwen2.5:3b qwen2.5:7b geodom-ai")

    def handle(self, *args, **o):
        rows = [json.loads(line) for line in (settings.AI_DIR / "datasets" / "llm" / "eval.jsonl").open(encoding="utf-8")]
        table = {}
        for model in o["models"]:
            tool_ok = args_ok = args_total = broken = 0
            seconds, misses = [], []
            for row in rows:
                started = time.time()
                try:
                    reply = requests.post(f"{settings.OLLAMA_URL}/api/chat", timeout=180, json={
                        "model": model, "stream": False, "tools": tools.SCHEMAS, "options": {"temperature": 0},
                        "messages": [{"role": "system", "content": llm.SYSTEM}, {"role": "user", "content": row["text"]}]}).json()["message"]
                except (requests.RequestException, ValueError, KeyError):
                    broken += 1
                    continue
                seconds.append(time.time() - started)
                calls = reply.get("tool_calls") or []
                name = calls[0]["function"]["name"] if calls else None
                got = calls[0]["function"].get("arguments") or {} if calls else {}
                if isinstance(got, str):
                    try:
                        got = json.loads(got)
                    except ValueError:
                        got, broken = {}, broken + 1
                if name == row["tool"]:
                    tool_ok += 1
                else:
                    misses.append(f"{row['text']} → {name or 'без инструмента'}, нужно {row['tool'] or 'без инструмента'}")
                for key, want in row["args"].items():
                    args_total += 1
                    args_ok += name == row["tool"] and same(key, want, got.get(key))
            table[model] = {"tool_accuracy": round(tool_ok / len(rows) * 100, 1),
                            "args_accuracy": round(args_ok / max(args_total, 1) * 100, 1),
                            "broken": broken, "seconds": round(sum(seconds) / max(len(seconds), 1), 2), "misses": misses[:15]}
            t = table[model]
            self.stdout.write(f"{model:<16} инструмент верно {t['tool_accuracy']}%, параметры верно {t['args_accuracy']}%, "
                              f"сбоев {broken}, {t['seconds']} с на ответ")
        out = settings.AI_DIR / "llm" / "eval.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        old = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
        out.write_text(json.dumps({**old, **table}, ensure_ascii=False, indent=1), encoding="utf-8")
        self.stdout.write(f"Реплик {len(rows)}. Отчёт: {out}")
