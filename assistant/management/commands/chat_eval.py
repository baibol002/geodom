"""Прогон 30 сценариев на текущей базе. В базу ничего не пишет, кроме метрик в строку рабочей версии чата."""
import json

from django.conf import settings
from django.core.management.base import BaseCommand

from assistant import nlu, scenarios
from pricing.registry import active


class Command(BaseCommand):
    help = "Прогнать сценарии чата: доля успешных диалогов, реплик до первого варианта, доля «не понял», ошибки"

    def handle(self, *args, **opts):
        summary, results = scenarios.run_all()
        self.stdout.write(f"Разбор: {nlu.mode()}")
        for r in results:
            mark = "ok " if r["success"] else "ERR"
            found = f", подходящих {r['suitable']}" if r["search"] else ""
            self.stdout.write(f"{mark} {r['name']}{found}" + "".join(f"\n    {e}" for e in r["errors"]))
        first = summary["turns_to_first_option"]
        self.stdout.write(
            f"Успешных диалогов: {summary['success']:.1f}% из {summary['scenarios']} (цель 70%)\n"
            f"Только поиск: {summary['search_success']:.1f}% из {summary['search_scenarios']}\n"
            f"Реплик до первого подходящего варианта: {'нет данных' if first is None else f'{first:.2f}'} (цель не более 4), вариант дошёл в {summary['search_reached']} сценариях\n"
            f"Ответов «не понял»: {summary['not_understood_share']:.1f}% из {summary['turns']} реплик (цель не более 10%)")
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        (settings.DATA_DIR / "chat_eval.json").write_text(json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")
        row = active("chat")
        if row:
            row.metrics = {**row.metrics, "dialogs": summary}
            row.save(update_fields=["metrics"])
