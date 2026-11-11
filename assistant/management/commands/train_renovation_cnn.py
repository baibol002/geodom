"""Дообучить сеть распознавания ремонта на папках CNN_DATASET/<класс>/*.jpg.

Делим фото 80/10/10: на обучающей части учим, по проверочной выбираем лучшую эпоху,
на отложенной считаем итог один раз. Начинаем с весов ImageNet (transfer learning),
первые эпохи учим только новый последний слой, потом всю сеть с меньшим шагом.
"""
import json
import random
import time
from collections import Counter

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from assistant import vision

MEAN, STD = [0.485, 0.456, 0.406], [0.229, 0.224, 0.225]


class Photos:
    """Фото и номер класса. На уровне модуля: на Windows загрузчики в отдельных процессах получают его копию."""

    def __init__(self, rows, prepare):
        self.rows, self.prepare = rows, prepare

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        from PIL import Image
        path, label = self.rows[i]
        return self.prepare(Image.open(path).convert("RGB")), label


class Command(BaseCommand):
    help = "Обучить нейросеть состояния ремонта и сохранить renovation_cnn.pt с отчётом"

    def add_arguments(self, parser):
        parser.add_argument("--arch", default="convnext_tiny", choices=sorted(vision.ARCHS))
        parser.add_argument("--epochs", type=int, default=12)
        parser.add_argument("--head-epochs", type=int, default=2, help="сколько эпох учить только последний слой")
        parser.add_argument("--batch", type=int, default=48)
        parser.add_argument("--lr", type=float, default=3e-4)
        parser.add_argument("--workers", type=int, default=4)
        parser.add_argument("--limit", type=int, default=0, help="не больше N фото на класс (для быстрой пробы)")
        parser.add_argument("--out", default=None, help="куда сохранить веса, по умолчанию RENOVATION_CNN")

    def handle(self, *args, **o):
        import torch
        from torch import nn
        from torch.utils.data import DataLoader
        from torchvision import transforms

        files = self.collect(o["limit"])
        train, valid, test = self.split(files)
        device = "cuda" if torch.cuda.is_available() else "cpu"
        self.stdout.write(f"Фото: обучение {len(train)}, проверка {len(valid)}, отложено {len(test)}. "
                          f"Классы {dict(Counter(c for _, c in files))}. Устройство: {device}")

        augment = transforms.Compose([transforms.RandomResizedCrop(224, scale=(0.5, 1)), transforms.RandomHorizontalFlip(),
                                      transforms.ColorJitter(0.25, 0.25, 0.2, 0.03), transforms.ToTensor(),
                                      transforms.Normalize(MEAN, STD), transforms.RandomErasing(0.2)])
        plain = transforms.Compose([transforms.Resize(256), transforms.CenterCrop(224), transforms.ToTensor(),
                                    transforms.Normalize(MEAN, STD)])

        loader = dict(batch_size=o["batch"], num_workers=o["workers"], pin_memory=device == "cuda",
                      persistent_workers=o["workers"] > 0)
        train_dl = DataLoader(Photos(train, augment), shuffle=True, drop_last=True, **loader)
        valid_dl = DataLoader(Photos(valid, plain), **loader)
        test_dl = DataLoader(Photos(test, plain), **loader)

        net = vision.build(vision.CLASSES, o["arch"], pretrained=True).to(device)
        counts = Counter(label for _, label in train)
        weights = torch.tensor([len(train) / (len(vision.CLASSES) * counts[i]) for i in range(len(vision.CLASSES))])
        loss_fn = nn.CrossEntropyLoss(weight=weights.to(device), label_smoothing=0.1)
        scaler = torch.amp.GradScaler(enabled=device == "cuda")
        head = [p for n, p in net.named_parameters() if n.startswith("classifier")]

        best, best_state, history = -1.0, None, []
        for epoch in range(o["epochs"]):
            warmup = epoch < o["head_epochs"]
            if epoch in (0, o["head_epochs"]):
                for p in net.parameters():
                    p.requires_grad = not warmup
                for p in head:
                    p.requires_grad = True
                params = head if warmup else net.parameters()
                optimizer = torch.optim.AdamW(params, lr=o["lr"] * (3 if warmup else 1), weight_decay=0.05)
                steps = len(train_dl) * (o["head_epochs"] if warmup else o["epochs"] - o["head_epochs"])
                schedule = torch.optim.lr_scheduler.OneCycleLR(optimizer, optimizer.param_groups[0]["lr"], total_steps=max(steps, 1),
                                                               pct_start=0.1)
            started, net = time.time(), net.train()
            total = 0.0
            for x, y in train_dl:
                x, y = x.to(device, non_blocking=True), y.to(device, non_blocking=True)
                with torch.autocast(device, enabled=device == "cuda"):
                    loss = loss_fn(net(x), y)
                optimizer.zero_grad(set_to_none=True)
                scaler.scale(loss).backward()
                scaler.step(optimizer)
                scaler.update()
                schedule.step()
                total += loss.item()
            report = self.evaluate(net, valid_dl, device)
            history.append({"epoch": epoch + 1, "loss": round(total / len(train_dl), 4), "valid_f1": report["macro_f1"],
                            "valid_acc": report["accuracy"]})
            self.stdout.write(f"эпоха {epoch + 1}/{o['epochs']}{' (только слой)' if warmup else ''}: потеря {total / len(train_dl):.3f}, "
                              f"проверка F1 {report['macro_f1']:.3f}, точность {report['accuracy']:.3f}, {time.time() - started:.0f} с")
            if report["macro_f1"] > best:
                best = report["macro_f1"]
                best_state = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}

        net.load_state_dict(best_state)
        final = self.evaluate(net, test_dl, device)
        path = o["out"] or settings.RENOVATION_CNN
        path = type(settings.RENOVATION_CNN)(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        torch.save({"state_dict": best_state, "classes": vision.CLASSES, "arch": o["arch"]}, path)
        summary = {"arch": o["arch"], "photos": {"train": len(train), "valid": len(valid), "test": len(test)},
                   "test": final, "history": history, "trained_at": time.strftime("%Y-%m-%d %H:%M")}
        path.with_suffix(".json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        vision.reset()
        self.stdout.write(f"\nОтложенная выборка ({len(test)} фото): точность {final['accuracy']:.3f}, macro-F1 {final['macro_f1']:.3f}")
        for code, row in final["classes"].items():
            self.stdout.write(f"  {vision.LABELS[code]:<28} точность {row['precision']:.2f}, полнота {row['recall']:.2f}, F1 {row['f1']:.2f}")
        self.stdout.write(f"Матрица ошибок (строки — правда, столбцы — ответ): {final['confusion']}")
        self.stdout.write(f"Сохранено: {path}")

    def collect(self, limit):
        rows = []
        for index, code in enumerate(vision.CLASSES):
            found = sorted((settings.CNN_DATASET / code).glob("*.jpg"))
            if limit:
                random.Random(index).shuffle(found)
                found = found[:limit]
            rows += [(p, index) for p in found]
        if not rows or len({c for _, c in rows}) < len(vision.CLASSES):
            raise CommandError(f"В {settings.CNN_DATASET} нужны фото всех классов: {', '.join(vision.CLASSES)}. "
                               "Сначала prepare_cnn_dataset или collect_photos.")
        return rows

    @staticmethod
    def split(rows):
        """По классам отдельно, чтобы доли классов в трёх частях совпадали."""
        train, valid, test = [], [], []
        for code in range(len(vision.CLASSES)):
            part = [r for r in rows if r[1] == code]
            random.Random(42 + code).shuffle(part)
            a, b = int(len(part) * 0.8), int(len(part) * 0.9)
            train += part[:a]
            valid += part[a:b]
            test += part[b:]
        return train, valid, test

    @staticmethod
    def evaluate(net, loader, device):
        import torch
        from sklearn.metrics import confusion_matrix, precision_recall_fscore_support
        net.eval()
        fact, pred = [], []
        with torch.no_grad(), torch.autocast(device, enabled=device == "cuda"):
            for x, y in loader:
                pred += net(x.to(device)).argmax(1).cpu().tolist()
                fact += y.tolist()
        labels = list(range(len(vision.CLASSES)))
        p, r, f, _ = precision_recall_fscore_support(fact, pred, labels=labels, zero_division=0)
        return {"accuracy": round(sum(a == b for a, b in zip(fact, pred)) / max(len(fact), 1), 4),
                "macro_f1": round(float(f.mean()), 4),
                "classes": {c: {"precision": round(float(p[i]), 3), "recall": round(float(r[i]), 3), "f1": round(float(f[i]), 3)}
                            for i, c in enumerate(vision.CLASSES)},
                "confusion": confusion_matrix(fact, pred, labels=labels).tolist()}
